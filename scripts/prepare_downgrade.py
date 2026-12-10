"""Safely convert quiescent paused/stopped Workbench job records before downgrading.

Acquires the Workbench single-instance lock throughout conversion, refuses to run if
any worker is active or if any film job holds an errorless task_pending frame that
older releases cannot recover, and converts paused/stopped records in
`.workbench/jobs/*.json` to `interrupted` without touching any `state.json` file.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import errno
import hashlib
import json
import os
import stat
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from h3ref import config, control, film, frames  # noqa: E402
from workbench import storyboard  # noqa: E402
from workbench.i18n import message  # noqa: E402
from workbench.instance import single_instance, validate_instance_path  # noqa: E402
from workbench.jobs import (  # noqa: E402
    ACTIVE_STATUSES,
    SETTLED_STATUSES,
    _DEFAULT_WORKER_LOCKED,
    _acquire_posix_worker_lock,
    _allow_frame_failure_downgrade,
    _drain_restore_edit_name,
    _film_billing_complete,
    _pending_edits_billing_complete,
    _pending_frame_has_output,
    _pid_reused,
    _posix_group_alive,
    _probe_output_dir_state,
    _record_billing_complete,
    _safe_read_json_dict,
    _safe_read_state_json_dict,
    _validate_and_pin_request,
    probe_worker_lock,
    process_alive,
    worker_locked,
    write_json,
)


def _downgrade_message(name, **values):
    lang = "zh-CN" if os.environ.get("H3_LANG", "").strip().lower().startswith("zh") else "en"
    return message(name, lang, **values)


def _probe_dir_writable_safe(directory: Path) -> bool:
    """Verify directory is not symlinked and supports atomic create+unlink without modifying existing files."""
    if control._has_symlink_ancestor(directory) or control.is_reparse_or_symlink(control._normalize_platform_root_alias(directory)):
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
    verify_path = False
    if out_dir is not None and inputs_name is not None:
        fd = control.open_safe_inputs_file(out_dir, inputs_name)
    else:
        if (
            control._has_symlink_ancestor(path.parent)
            or control.is_reparse_or_symlink(control._normalize_platform_root_alias(path.parent))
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
            verify_path = True
    try:
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            st = os.fstat(handle.fileno())
            if verify_path and (control._has_symlink_ancestor(path) or not os.path.samestat(st, os.lstat(path))):
                raise PermissionError(f"Unsafe file replacement: {path}")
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


def _errorless_pending_frames(state: dict | None, frame_edit: dict | None) -> tuple[list[str], bool]:
    blockers: list[str] = []
    unreadable = False
    raw_frames = (state or {}).get("frames")
    if raw_frames is not None and not isinstance(raw_frames, dict):
        return [], True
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
    if frame_edit and not frame_edit.get("applied"):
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


def _check_downgrade_backup_dirs(media_dir: Path, prefixes: tuple[str, ...]) -> list:
    try:
        names = control.safe_list_children(media_dir)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f"Unsafe or unreadable media directory: {media_dir}") from exc
    backups = []
    for name in sorted(names):
        if not name.startswith(prefixes):
            continue
        backup = media_dir / name
        try:
            children = sorted(control.safe_list_children(backup))
            signature = b"h3-submit\n" if name.startswith(".submit-") else b"h3-redo\n"
            _, marker = control.safe_read_child_bytes(backup, ".committed", max_bytes=len(signature))
            if ".pending" in children or marker != signature:
                raise ValueError(f"Uncommitted media backup: {backup}")
            media = [child for child in children if child != ".committed"]
            if name.startswith(".submit-") and media:
                raise ValueError(f"Media remains in submission backup: {backup}")
            for child in media:
                control.safe_child_exists(backup, child)
            backups.append((name, children, marker.decode("ascii")))
        except OSError as exc:
            raise ValueError(f"Unsafe or unreadable media backup: {backup}") from exc
    return backups


def _inspect_one(out_dir: Path | None, record: dict) -> bytes:
    unsettled = record.get("has_unsettled_tasks") or record.get("state_unreadable")
    if out_dir is None:
        status = record.get("status")
        missing_flags = status != "succeeded" and (
            "has_unsettled_tasks" not in record or "state_unreadable" not in record
        )
        if "billing_complete" in record and record["billing_complete"] is not True:
            raise ValueError(_downgrade_message("downgrade_offline_billing"))
        if (unsettled or status in ("paused", "stopped") or missing_flags
                or (record.get("state_seeded") is True and status != "succeeded")):
            raise ValueError("output directory is missing; cannot verify single-clip paid task state")
        return b""
    state_path = control.safe_output_child(out_dir, "state.json")
    req_path = control.safe_inputs_child(out_dir, "request.json")
    state, state_bad = _safe_read_state_json_dict(state_path) if state_path is not None else (None, True)
    request, req_bad = _safe_read_json_dict(req_path) if req_path is not None else (None, True)
    if state_bad or req_bad:
        raise ValueError("single-clip state.json or inputs/request.json is unreadable; cannot verify paid task state")
    if request is not None:
        identity = {"kind": "one", "output_dir": str(out_dir), **record}
        pinned, invalid = _validate_and_pin_request(request, identity)
        if invalid or pinned is None:
            raise ValueError(_downgrade_message("downgrade_request_mismatch"))
    if (state is None and (unsettled or request is not None or record.get("state_seeded"))
            or unsettled and not (state or {}).get("task")):
        raise ValueError("single-clip state.json is missing or incomplete; cannot verify paid task state")
    backups = _check_downgrade_backup_dirs(out_dir, (".submit-",))
    clip_exists = False
    try:
        fd, st = control.open_safe_regular_file(out_dir, "clip.mp4")
    except FileNotFoundError:
        has_output = False
    except OSError as exc:
        raise ValueError(f"clip.mp4 is unreadable: {exc}") from exc
    else:
        os.close(fd)
        clip_exists = True
        has_output = st.st_size > 0
    _check_record_billing(state or {}, "state.json", has_output=has_output, segment=True)
    if state:
        task = state.get("task")
        cny = state.get("cny")
        if not has_output and _requires_billed_media(state):
            raise ValueError(_downgrade_message("downgrade_incomplete_billing", location="state.json"))
        if clip_exists and ((state.get("terminal_failed") and (cny is not None or state.get("file")))
                            or (not has_output and cny is not None)):
            raise ValueError(_downgrade_message("segment_media", path=out_dir / "clip.mp4"))
        if (task is not None and (not isinstance(task, str) or not task.strip())
                or state.get("submission_unknown")
                or task and not state.get("terminal_failed") and not state.get("h3")
                and not (cny is not None and has_output)):
            raise ValueError("single-clip paid task state is incomplete; retrieve it before downgrading")
    return hashlib.sha256(json.dumps((state, request, backups), ensure_ascii=True).encode("ascii")).digest()


def _check_downgrade_billing(records, location: str, *, demo: bool = False) -> None:
    if records is None:
        return
    if not isinstance(records, dict) or any(
        not isinstance(key, str) or not isinstance(rec, dict) for key, rec in records.items()
    ):
        raise ValueError(f"{location} is unreadable; inspect before downgrading")
    if not demo:
        for key, rec in records.items():
            _check_record_billing(rec, f"{location}.{key}")


def _check_record_billing(record: dict, location: str, *, has_output: bool = False, segment: bool = False) -> None:
    if film.has_prior_billing(record):
        raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
    if "file" in record and not record["file"] and any(
        record.get(field) is not None for field in ("cny", "coins", "run_s")
    ):
        raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
    cny = record.get("cny")
    if cny is not None and frames.finite_nonnegative_number(cny) is None:
        raise ValueError(_downgrade_message("downgrade_invalid_cost", location=location))
    if not _record_billing_complete(record, has_output=bool(has_output or record.get("file") or record.get("downloaded")),
                                    segment=segment):
        raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))


def _requires_billed_media(record: dict, *, segment=True) -> bool:
    metrics = ("cny", "coins", "run_s") if segment else ("cny",)
    return (bool(record.get("task")) or "file" not in record) and (
        record.get("billing_complete") is False or any(record.get(field) is not None for field in metrics)
    )


def _check_downgrade_frame_media(root: Path, records: dict | None) -> None:
    for key, rec in (records or {}).items():
        if not _requires_billed_media(rec, segment=False):
            continue
        location = f"state.json:frames.{key}"
        try:
            has_output = control.require_nonempty_regular_file(root, f"frames/{key}.png")
        except OSError as exc:
            raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location)) from exc
        if frames.task_pending(rec) or not has_output:
            raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))


def _check_downgrade_segment_tails(root: Path, records: dict | None, location: str, *, demo=False) -> None:
    if records is None:
        return
    if not isinstance(records, dict) or any(
        not isinstance(key, str) or not isinstance(rec, dict) for key, rec in records.items()
    ):
        raise ValueError(f"{location} is unreadable; inspect before downgrading")
    for idx, rec in records.items():
        requires_media = not demo and _requires_billed_media(rec)
        if not (rec.get("file") or rec.get("cny") is not None or rec.get("billing_complete") is False or requires_media):
            continue
        if not idx.isascii() or not idx.isdecimal():
            raise ValueError(f"{location} has an invalid segment index {idx!r}; inspect before downgrading")
        number = int(idx) + 1
        clip = f"clips/seg{number}.mp4"
        if rec.get("cny") is not None or rec.get("file") or requires_media:
            try:
                fd, st = control.open_safe_regular_file(root, clip)
            except FileNotFoundError:
                if requires_media:
                    raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=f"{location}.{idx}")) from None
            except OSError as exc:
                raise ValueError(_downgrade_message("segment_media", path=root / clip)) from exc
            else:
                os.close(fd)
                if st.st_size == 0 or rec.get("terminal_failed"):
                    raise ValueError(_downgrade_message("segment_media", path=root / clip))
        if not rec.get("terminal_failed") and film._segment_needs_tail(root, number - 1, rec):
            raise ValueError(_downgrade_message("segment_media", path=root / "clips" / f"seg{number}-last.jpg"))


def _has_billing_or_output(record) -> bool:
    return isinstance(record, dict) and (
        record.get("cny") is not None or record.get("billing_complete") is False
        or bool(record.get("file")) or film.has_prior_billing(record)
    )


def _check_legacy_segment_tasks(records, location):
    for key, rec in (records or {}).items():
        if rec.get("submission_unknown"):
            raise ValueError(f"{location}.{key} has an unknown submission that older releases cannot recover")
        legacy_unresolved = "subtitles" not in rec and bool(
            rec.get("submitted") or rec.get("phase") in ("submit", "poll", "download", "tail")
            or ("file" in rec and not rec.get("file"))
        )
        if film._segment_task_unresolved(rec) and not legacy_unresolved:
            raise ValueError(f"{location}.{key} has an unresolved task that older releases cannot recover")


def _inspect_film(out_dir: Path, record: dict) -> tuple[bytes, tuple[Path, dict, str | None] | None]:
    """Read the same downgrade inputs during scanning and under the worker lock."""
    state_path = control.safe_output_child(out_dir, "state.json")
    fe_path = control.safe_inputs_child(out_dir, "frame-edit.json")
    state, state_bad = _safe_read_state_json_dict(state_path) if state_path else (None, True)
    frame_edit, fe_bad = _safe_read_json_dict(fe_path) if fe_path else (None, True)
    blockers, invalid_frames = _errorless_pending_frames(state, frame_edit)
    if state_bad or fe_bad or invalid_frames:
        raise ValueError("state.json or inputs/frame-edit.json is unreadable; inspect before downgrading")
    if blockers:
        raise ValueError(
            f"has errorless pending frame task(s) [{', '.join(blockers)}] "
            "that older releases cannot recover; resume with intent='retrieve_only' before downgrading"
        )
    backups = _check_downgrade_backup_dirs(out_dir / "clips", (".redo-", ".submit-"))
    staged_backups = []
    demo = bool(record.get("demo"))
    live_frames = (state or {}).get("frames")
    live_segments = (state or {}).get("segs")
    _check_downgrade_billing(live_frames, "state.json:frames", demo=demo)
    if not demo:
        _check_downgrade_frame_media(out_dir, live_frames)
    _check_downgrade_segment_tails(out_dir, live_segments, "state.json:segs", demo=demo)
    _check_downgrade_billing(live_segments, "state.json:segs", demo=demo)
    if not demo:
        _check_legacy_segment_tasks(live_segments, "state.json:segs")
    if frame_edit and not frame_edit.get("applied"):
        try:
            frame_has_output = _pending_frame_has_output(out_dir, frame_edit.get("revision"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"inputs/frame-edit.json references an unsafe or unreadable PNG: {exc}") from exc
        if not demo:
            location = "inputs/frame-edit.json"
            if (not frame_edit.get("downloaded") and not (frame_edit.get("task_failed") or frame_edit.get("moderation_error"))
                    and (frame_edit.get("cny") is not None or frame_edit.get("billing_complete", True) is not True
                         or film.has_prior_billing(frame_edit))):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
            _check_record_billing(frame_edit, location, has_output=frame_has_output is True)
            previous = frame_edit.get("previous")
            frame_name = frame_edit.get("key")
            live = (live_frames or {}).get(frame_name, {}) if isinstance(frame_name, str) else {}
            if not isinstance(previous, dict):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
            _check_record_billing(previous, f"{location}:previous")
            revision = frame_edit.get("revision")
            unconfirmed = live.get("unconfirmed_billing") if isinstance(live, dict) else None
            billed_revision = (isinstance(live, dict) and control.valid_revision(revision)
                               and live.get("billed_edit_revision") == revision
                               and not (isinstance(unconfirmed, dict) and unconfirmed.get("edit_revision") == revision))
            failed = frame_edit.get("task_failed") or frame_edit.get("moderation_error")
            unlocked = frame_edit.get("submission_unlocked") and not frame_edit.get("task")
            already_billed = billed_revision or (frame_edit.get("task") and live.get("billed_task") == frame_edit["task"])
            if failed and (frame_edit.get("downloaded") or frame_has_output or
                           (_has_billing_or_output(frame_edit) and not already_billed)):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
            if not unlocked and (
                (frames.task_pending(live) and live.get("task") != frame_edit.get("task"))
                or (not failed and storyboard.frame_edit_conflicts_with_live(frame_edit, live))
                or (not (failed and already_billed) and (
                    _has_billing_or_output(frame_edit) or frame_has_output or frame_edit.get("downloaded")
                    or frames.task_pending(frame_edit)
                ) and live.get("revision") != revision and live.get("cny") is not None
                    and not frames._strict_value_equal(previous.get("cny"), live["cny"]))
            ):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
    unknown_frames = [
        f"state.json:frames.{key}"
        for key, frame in ((state or {}).get("frames") or {}).items()
        if frame.get("submission_unknown") and not frame.get("task")
    ]
    if (
        frame_edit and not frame_edit.get("applied")
        and frame_edit.get("submission_unknown") and not frame_edit.get("task")
    ):
        unknown_frames.append(f"inputs/frame-edit.json:{frame_edit.get('key') or '?'}")
    if unknown_frames:
        raise ValueError(
            f"has unknown frame submissions [{', '.join(unknown_frames)}]; "
            "verify acceptance in APIMart and resolve the unknown submissions before downgrading"
        )

    req_path = control.safe_inputs_child(out_dir, "request.json")
    if req_path is None:
        raise ValueError("inputs/request.json is unsafe; inspect before downgrading")
    req_doc, req_bad = _safe_read_json_dict(req_path)
    if req_bad:
        raise ValueError("inputs/request.json is unreadable; inspect before downgrading")
    pinned = None
    if req_doc is not None:
        identity = {"kind": "film", "output_dir": str(out_dir), **record}
        pinned, invalid = _validate_and_pin_request(
            req_doc, identity,
            allow_frame_failure_downgrade=_allow_frame_failure_downgrade(out_dir, req_doc, identity),
        )
        if invalid or pinned is None:
            raise ValueError(_downgrade_message("downgrade_request_mismatch"))
    if not control.valid_reset_skipped_segments(req_doc or {}):
        raise ValueError("inputs/request.json reset_skipped_segments is unreadable")
    if (req_doc or {}).get("reset_skipped_segments"):
        raise ValueError("inputs/request.json reset_skipped_segments must be resolved before downgrading")
    raw_redo = (req_doc or {}).get("redo")
    if raw_redo is not None and not (isinstance(raw_redo, list) and all(type(n) is int and n > 0 for n in raw_redo)):
        raise ValueError("inputs/request.json redo is unreadable")
    review_path = control.safe_inputs_child(out_dir, "review.json")
    review, review_bad = _safe_read_json_dict(review_path) if review_path else (None, True)
    if review_bad:
        raise ValueError("inputs/review.json is unreadable; inspect before downgrading")
    dirty = (review or {}).get("dirty_segments", [])
    if not isinstance(dirty, list) or any(type(n) is not int or n <= 0 for n in dirty):
        raise ValueError("inputs/review.json dirty_segments is unreadable")
    redo = (raw_redo or []) if not (req_doc or {}).get("reset_applied") else []
    invalidated = sorted(set(redo) | set(dirty))
    if not demo and invalidated:
        mode = (req_doc or {}).get("frames")
        for key in film.invalidated_segment_records(live_segments or {}, mode, invalidated, job_dir=out_dir):
            number = int(key) + 1
            live = live_segments[key]
            if (film._segment_task_unresolved(live) or _has_billing_or_output(live)
                    or any(live.get(field) is not None for field in ("coins", "run_s"))
                    or control.require_nonempty_regular_file(out_dir, f"clips/seg{number}.mp4")
                    or control.require_nonempty_regular_file(out_dir, f"clips/seg{number}-last.jpg")):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=f"state.json:segs.{key}"))
        for number in invalidated:
            if (control.require_nonempty_regular_file(out_dir, f"clips/seg{number}.mp4")
                    or control.require_nonempty_regular_file(out_dir, f"clips/seg{number}-last.jpg")):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=f"clips/seg{number}.mp4"))
    restore_op = (req_doc or {}).get("_restore_operation")
    restore_edit_name = _drain_restore_edit_name(restore_op)

    legacy_untracked = record.get("status") != "succeeded" and (
        "has_unsettled_tasks" not in record or "state_unreadable" not in record
    )
    check_ops = not record.get("demo") and (
        record.get("has_unsettled_tasks") or record.get("state_unreadable") or legacy_untracked
    )
    se_path = control.safe_inputs_child(out_dir, "segment-edit.json")
    segment_edit, se_bad = _safe_read_json_dict(se_path) if se_path else (None, True)
    if se_bad:
        raise ValueError("inputs/segment-edit.json is unreadable; inspect before downgrading")
    if check_ops and state is None:
        raise ValueError("state.json is missing while record flags unsettled or unreadable state")
    if check_ops and record.get("operation") == "frame" and frame_edit is None:
        raise ValueError("inputs/frame-edit.json is missing while record flags unsettled or unreadable frame state")
    if check_ops and record.get("operation") == "segment" and segment_edit is None:
        raise ValueError("inputs/segment-edit.json is missing while record flags unsettled or unreadable segment state")

    staged = None
    if segment_edit and not segment_edit.get("applied"):
        rev = segment_edit.get("revision")
        staged_path = control.safe_staged_state_path(out_dir, rev)
        if staged_path is None:
            raise ValueError("staged state.json path is unsafe; inspect before downgrading")
        staged_backups = _check_downgrade_backup_dirs(staged_path.parent / "clips", (".redo-", ".submit-"))
        staged, staged_bad = _safe_read_state_json_dict(staged_path)
        if staged_bad or (check_ops and staged is None):
            raise ValueError(f"inputs/segment-{rev}/state.json is unreadable or missing; inspect before downgrading")
        if staged is not None:
            staged_segments = staged.get("segs")
            staged_location = f"inputs/segment-{rev}/state.json:segs"
            _check_downgrade_segment_tails(staged_path.parent, staged_segments, staged_location, demo=demo)
            _check_downgrade_billing(staged_segments, staged_location, demo=demo)
            if not demo:
                _check_legacy_segment_tasks(staged_segments, staged_location)
            _check_downgrade_billing(staged.get("frames"), f"inputs/segment-{rev}/state.json:frames", demo=demo)
            if not demo and any(
                rec.get("terminal_failed") and (rec.get("cny") is not None or rec.get("billing_complete") is False)
                for rec in (staged_segments or {}).values()
            ):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=staged_location))
        if not demo:
            number = segment_edit.get("number")
            if type(number) is not int or number < 1:
                raise ValueError(_downgrade_message("downgrade_request_mismatch"))
            previous = segment_edit.get("previous")
            location = "inputs/segment-edit.json"
            if not isinstance(previous, dict):
                raise ValueError(_downgrade_message("downgrade_request_mismatch"))
            _check_record_billing(previous, f"{location}:previous", segment=True)
            index = str(number - 1)
            live = (live_segments or {}).get(index, {})
            staged_record = ((staged or {}).get("segs") or {}).get(index, {})
            clip_name = f"seg{number}.mp4"
            try:
                clip_exists = control.safe_child_exists(staged_path.parent / "clips", clip_name)
            except OSError as exc:
                raise ValueError(_downgrade_message("segment_media", path=staged_path.parent / "clips" / clip_name)) from exc
            if (_has_billing_or_output(previous) or _has_billing_or_output(live)) and (
                _has_billing_or_output(staged_record) or segment_edit.get("generated") or clip_exists
                or film._segment_task_unresolved(staged_record, job_dir=staged_path.parent, clip_path=f"clips/{clip_name}")
            ):
                raise ValueError(_downgrade_message("downgrade_incomplete_billing", location=location))
    if not demo:
        if not _film_billing_complete(
            out_dir, (state or {}).get("frames") or {}, (state or {}).get("segs") or {},
        ):
            raise ValueError(_downgrade_message("downgrade_incomplete_billing", location="state.json"))
        if segment_edit and not segment_edit.get("applied") and not _pending_edits_billing_complete(out_dir, state or {}):
            raise ValueError(_downgrade_message("downgrade_incomplete_billing", location="inputs/segment-edit.json"))

    restore_req = None
    if restore_edit_name is not None:
        restore_edit = frame_edit if restore_edit_name == "frame-edit.json" else segment_edit
        restore_req = (req_path, pinned, restore_op if restore_edit and not restore_edit.get("applied") else None)
    fingerprint = hashlib.sha256(
        json.dumps((state, frame_edit, segment_edit, staged, req_doc, review, backups, staged_backups), ensure_ascii=True).encode("ascii")
    ).digest()
    return fingerprint, restore_req


def _acquire_downgrade_lock(out_dir: Path, *, restore_request: bool, create: bool = True):
    try:
        if os.name == "nt":
            inputs = out_dir / "inputs"
            if _probe_output_dir_state(inputs) != "dir":
                raise FileNotFoundError(_downgrade_message("downgrade_changed_inputs", path=inputs))
            return control.acquire_windows_worker_lock(out_dir, create=create)
        handle = (_acquire_posix_worker_lock(out_dir) if create
                  else _acquire_posix_worker_lock(out_dir, create=False))
    except OSError as exc:
        if not create or restore_request or exc.errno not in (errno.EACCES, errno.EROFS):
            raise
        # A record-only conversion can proceed when there is no lock to hold
        # and permissions prevent workers from creating one in inputs/.
        try:
            fd = control.open_safe_posix_worker_lock(out_dir, create=False)
        except FileNotFoundError:
            return None
        os.close(fd)
        raise
    if handle is None:
        raise FileNotFoundError(_downgrade_message("downgrade_changed_inputs", path=out_dir))
    try:
        if control._supports_posix_dir_fd_ops():
            dfd = control._open_safe_inputs_dir_fd(out_dir, create_inputs=False)
            if dfd is None:
                raise FileNotFoundError(_downgrade_message("downgrade_changed_inputs", path=out_dir))
            try:
                lock_stat = os.lstat("worker.lock", dir_fd=dfd)
            finally:
                os.close(dfd)
        else:
            lock_stat = (out_dir / "inputs" / "worker.lock").lstat()
        if not os.path.samestat(os.fstat(handle.fileno()), lock_stat):
            raise OSError(_downgrade_message("downgrade_changed_lock"))
    except BaseException:
        handle.close()
        raise
    return handle


def _inputs_signature(out_dir: Path) -> tuple[str, tuple[int, int] | None]:
    inputs = out_dir / "inputs"
    state = _probe_output_dir_state(inputs)
    if state != "dir":
        return state, None
    try:
        info = inputs.lstat()
    except OSError:
        return "unreadable", None
    if not stat.S_ISDIR(info.st_mode) or control.stat_is_reparse_or_symlink(info):
        return "unreadable", None
    return state, (info.st_dev, info.st_ino)


def _revalidate_candidate(candidate, expected_inputs) -> None:
    path, record, out_dir, fingerprint, _ = candidate
    current, bad = _safe_read_json_dict(path)
    if bad or current != record:
        raise ValueError("job metadata changed after preflight")
    current_out = Path(record["output_dir"]) if record.get("output_dir") else None
    if current_out is not None and _probe_output_dir_state(current_out) != ("dir" if out_dir is not None else "missing"):
        raise ValueError("output directory changed after preflight")
    if out_dir is not None and _inputs_signature(out_dir) != expected_inputs:
        raise ValueError(_downgrade_message("downgrade_changed_inputs", path=out_dir))
    if fingerprint is not None:
        if record.get("kind") == "one":
            current_fingerprint = _inspect_one(out_dir, current)
        else:
            current_fingerprint, _ = _inspect_film(out_dir, current)
        if current_fingerprint != fingerprint:
            raise ValueError("state or request changed after preflight")


def _raise_worker_lock_fd_limit(count: int) -> None:
    import resource

    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        desired = count + 32 if hard == resource.RLIM_INFINITY else min(hard, count + 32)
        if soft != resource.RLIM_INFINITY and soft < desired:
            resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
    except (OSError, ValueError):
        # The lock acquisition path handles a hard budget we cannot expand.
        return


def _rollback_written(written_jobs, *, reacquire_locks: bool) -> list[str]:
    unrolled = []
    for jid, backups in reversed(written_jobs):
        failed_restore = False
        for path, original, written, lock_dir, expected_inputs in reversed(backups):
            try:
                with ExitStack() as rollback_lock:
                    if reacquire_locks and lock_dir is not None:
                        handle = _acquire_downgrade_lock(lock_dir, restore_request=True)
                        rollback_lock.callback(handle.close)
                    if lock_dir is not None and _inputs_signature(lock_dir) != expected_inputs:
                        raise OSError("inputs directory changed before rollback")
                    current = _safe_read_backup_text(
                        path, out_dir=lock_dir, inputs_name="request.json" if lock_dir is not None else None,
                    )
                    if current == original:
                        continue
                    if current != written:
                        raise OSError("file changed after downgrade write")
                    control.atomic_write_text_safe(path, original)
                    control.fsync_directory(path.parent)
            except (OSError, UnicodeError):
                failed_restore = True
                break
        if failed_restore:
            unrolled.append(jid)
    return list(reversed(unrolled))


def _probe_downgrade_worker_lock(out_dir: Path) -> str:
    if os.name != "nt":
        return probe_worker_lock(str(out_dir))
    try:
        with control.acquire_windows_worker_lock(out_dir, create=False):
            return "unlocked"
    except FileNotFoundError:
        return "unlocked"
    except BlockingIOError:
        return "held"
    except OSError:
        return "unreadable"


def prepare_downgrade(storage: Path, *, dry_run: bool = False) -> tuple[int, list[str], list[str]]:
    """Validate quiescence and convert paused/stopped records to interrupted.

    Returns (converted_count, converted_ids, blocker_messages).
    When preflight reports blockers, no job records or requests are modified.
    """
    storage = Path(storage)
    with ExitStack() as locks:
        try:
            validate_instance_path(storage)
            storage = control._normalize_platform_root_alias(storage)
            locks.enter_context(single_instance(storage, create=not dry_run))
        except OSError as exc:
            return 0, [], [f"{storage}: cannot lock Workbench storage ({exc})"]
        jobs_dir = storage / "jobs"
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

        candidates: list[tuple[Path, dict, Path | None, bytes | None, tuple[Path, dict, str | None] | None]] = []
        historical = []
        blockers: list[str] = []
        lock_label = "Windows" if os.name == "nt" else "POSIX"

        for path in json_paths:
            record, bad = _safe_read_json_dict(path)
            if bad or record is None:
                blockers.append(f"{path.name}: corrupt or unreadable job metadata")
                continue
            jid = str(record.get("id") or path.stem)
            status = record.get("status")
            if record.get("kind") not in ("film", "one") or not isinstance(record.get("demo", False), bool):
                blockers.append(f"job {jid}: invalid kind or demo flag in job metadata")
                continue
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
            if not isinstance(status, str) or status not in SETTLED_STATUSES:
                blockers.append(f"job {jid}: invalid status={status!r}; inspect before downgrading")
                continue
            if record.get("cleanup_failed"):
                blockers.append(
                    f"job {jid}: cleanup_failed=True; confirm orphan process exited before downgrading"
                )
                continue
            if record.get("error_code") == "rollback_failed":
                blockers.append(f"job {jid}: " + _downgrade_message("downgrade_request_mismatch"))
                continue
            pid = record.get("pid")
            pid_reused = _pid_reused(pid, record.get("pid_identity"))
            out_state = _probe_output_dir_state(out_dir) if out_dir is not None else "missing"
            if out_dir is not None and out_state == "unreadable":
                blockers.append(
                    f"job {jid}: output_dir is unreadable or symlinked ({out_raw or ''}); inspect before downgrading"
                )
                continue
            had_posix_lock = False
            if out_dir and (os.name != "nt" or worker_locked is _DEFAULT_WORKER_LOCKED):
                if out_state == "dir":
                    inputs_dir = out_dir / "inputs"
                    inputs_state = _probe_output_dir_state(inputs_dir)
                    if inputs_state == "unreadable":
                        blockers.append(f"job {jid}: inputs directory is unreadable or symlinked in {out_dir}")
                        continue
                    try:
                        had_posix_lock = control.safe_child_exists(inputs_dir, "worker.lock")
                    except OSError:
                        blockers.append(f"job {jid}: {lock_label} worker.lock is unreadable or unsafe in {out_dir}")
                        continue
                if worker_locked is not _DEFAULT_WORKER_LOCKED:
                    if worker_locked(str(out_dir)):
                        blockers.append(f"job {jid}: POSIX worker.lock is still held in {out_dir}")
                        continue
                else:
                    lock_state = _probe_downgrade_worker_lock(out_dir)
                    if lock_state == "held":
                        blockers.append(f"job {jid}: {lock_label} worker.lock is still held in {out_dir}")
                        continue
                    if lock_state == "unreadable":
                        blockers.append(f"job {jid}: {lock_label} worker.lock is unreadable or unsafe in {out_dir}")
                        continue
            if os.name != "nt" and pid and not pid_reused and _posix_group_alive(pid):
                blockers.append(f"job {jid}: POSIX orphan worker process group pid={pid} is still alive")
                continue
            skip_posix_pid = os.name != "nt" and (status in ("interrupted", "stopped") or had_posix_lock)
            if not skip_posix_pid and not pid_reused and pid and pid != os.getpid() and process_alive(pid):
                blockers.append(f"job {jid}: worker pid={pid} is still alive")
                continue

            fingerprint = restore_req = None
            if record.get("kind") == "film":
                if out_state == "dir" and out_dir is not None:
                    try:
                        fingerprint, restore_req = _inspect_film(out_dir, record)
                    except (OSError, ValueError) as exc:
                        blockers.append(f"job {jid}: {exc}")
                        continue
                else:
                    if not record.get("demo") and "billing_complete" in record and record["billing_complete"] is not True:
                        blockers.append(f"job {jid}: {_downgrade_message('downgrade_offline_billing')}")
                        continue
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

            elif record.get("kind") == "one" and not record.get("demo"):
                try:
                    fingerprint = _inspect_one(out_dir if out_state == "dir" else None, record)
                except (OSError, ValueError) as exc:
                    blockers.append(f"job {jid}: {exc}")
                    continue

            if status in ("paused", "stopped") or restore_req is not None:
                candidates.append((path, record, out_dir if out_state == "dir" else None, fingerprint, restore_req))
            elif not dry_run and not record.get("demo") and out_state == "dir":
                historical.append((path, record, out_dir, fingerprint, None))

        if blockers:
            return 0, [], blockers

        use_worker_lock = not dry_run and worker_locked is _DEFAULT_WORKER_LOCKED
        sequential_locks = False
        expected_inputs = {}
        unlocked_historical = []
        if not dry_run and (candidates or historical):
            if candidates and not _probe_dir_writable_safe(jobs_dir):
                blockers.append(f"jobs directory is not writable or unsafe: {jobs_dir}")
                return 0, [], blockers
            lock_targets: dict[str | tuple[int, int], tuple[str, Path, bool, bool]] = {}
            candidate_paths = {candidate[0] for candidate in candidates}
            has_historical_locks = False
            checked_write_dirs: set[str] = set()
            for path, record, out_dir, _, restore_req in [*candidates, *historical]:
                jid = str(record.get("id") or path.stem)
                create_lock = path in candidate_paths
                if out_dir is None:
                    if restore_req is not None:
                        blockers.append(f"job {jid}: output_dir is missing or unsafe for request.json restoration")
                    continue
                inputs_state, identity = expected_inputs[path] = _inputs_signature(out_dir)
                if inputs_state == "unreadable":
                    blockers.append(f"job {jid}: inputs directory is unreadable or symlinked in {out_dir}")
                    continue
                if inputs_state != "dir":
                    if restore_req is not None:
                        blockers.append(f"job {jid}: inputs directory is missing or unsafe in {out_dir}")
                dir_key = os.path.normcase(os.fspath(control._normalize_platform_root_alias(out_dir)))
                lock_key = dir_key if identity is None or identity[1] == 0 else identity
                if use_worker_lock:
                    if not create_lock:
                        try:
                            has_lock = control.safe_child_exists(out_dir / "inputs", "worker.lock")
                        except OSError as exc:
                            blockers.append(f"job {jid}: {_downgrade_message('downgrade_changed_lock')}: {exc}")
                            continue
                        if not has_lock:
                            if lock_key not in lock_targets:
                                unlocked_historical.append((jid, out_dir))
                            continue
                        has_historical_locks = True
                    if inputs_state == "dir":
                        previous = lock_targets.get(lock_key)
                        if previous is None or (restore_req is not None and not previous[2]):
                            lock_targets[lock_key] = (jid, Path(dir_key), restore_req is not None, create_lock)
                if inputs_state == "dir" and restore_req is not None and dir_key not in checked_write_dirs:
                    checked_write_dirs.add(dir_key)
                    if not _probe_dir_writable_safe(out_dir / "inputs"):
                        blockers.append(f"job {jid}: inputs directory is not writable in {out_dir}")
            if blockers:
                return 0, [], blockers

            ordered_locks = sorted(lock_targets.values(), key=lambda item: item[1])
            if ordered_locks and os.name != "nt":
                _raise_worker_lock_fd_limit(len(ordered_locks))
            candidate_locks = locks.enter_context(ExitStack())
            for jid, out_dir, restore_request, create_lock in ordered_locks:
                try:
                    if create_lock:
                        handle = _acquire_downgrade_lock(out_dir, restore_request=restore_request)
                    else:
                        handle = _acquire_downgrade_lock(out_dir, restore_request=False, create=False)
                except BlockingIOError:
                    return 0, [], [f"job {jid}: {lock_label} worker.lock is still held in {out_dir}"]
                except OSError as exc:
                    if exc.errno not in (errno.EMFILE, errno.ENFILE):
                        return 0, [], [f"job {jid}: {lock_label} worker.lock is unreadable or unsafe in {out_dir}"]
                    if has_historical_locks:
                        return 0, [], [f"job {jid}: {_downgrade_message('downgrade_lock_capacity')}"]
                    candidate_locks.close()
                    sequential_locks = True
                    break
                if handle is not None:
                    candidate_locks.callback(handle.close)

            if sequential_locks:
                # A hard descriptor limit can prevent holding the full batch.
                # Verify all locks before any writes, then recheck each under its own lock.
                for jid, out_dir, _, _ in ordered_locks:
                    lock_state = _probe_downgrade_worker_lock(out_dir)
                    if lock_state == "held":
                        return 0, [], [f"job {jid}: {lock_label} worker.lock is still held in {out_dir}"]
                    if lock_state == "unreadable":
                        return 0, [], [f"job {jid}: {lock_label} worker.lock is unreadable or unsafe in {out_dir}"]

            for candidate in [*candidates, *historical]:
                path, record, *_ = candidate
                jid = str(record.get("id") or path.stem)
                try:
                    _revalidate_candidate(candidate, expected_inputs.get(path))
                except (OSError, ValueError) as exc:
                    return 0, [], [f"job {jid}: {exc}"]

        def historical_lock_changes():
            # Leave old job layouts untouched. A new lock file means a CLI may
            # have started since preflight, even if it has already released the lock.
            for jid, out_dir in unlocked_historical:
                try:
                    if control.safe_child_exists(out_dir / "inputs", "worker.lock"):
                        return [f"job {jid}: {_downgrade_message('downgrade_changed_lock')}"]
                except OSError as exc:
                    return [f"job {jid}: {_downgrade_message('downgrade_changed_lock')}: {exc}"]
            return []

        def rollback(written_jobs):
            unrolled = _rollback_written(written_jobs, reacquire_locks=sequential_locks)
            if unrolled:
                print(f"WARNING: {_downgrade_message('downgrade_rollback_incomplete', jobs=', '.join(unrolled))}", file=sys.stderr)
            return unrolled

        converted_ids: list[str] = []
        written_jobs = []
        if not dry_run:
            blockers = historical_lock_changes()
            if blockers:
                return 0, [], blockers

        for candidate in candidates:
            path, record, out_dir, _, restore_req = candidate
            jid = str(record.get("id") or path.stem)
            updated = dict(record)
            if updated.get("status") in ("paused", "stopped"):
                updated["status"] = "interrupted"
            updated.pop("pid", None)
            if restore_req is not None and restore_req[2]:
                updated["operation"] = restore_req[2]
            if not dry_run:
                job_backups = []
                with ExitStack() as current_lock:
                    if sequential_locks:
                        try:
                            if out_dir is not None and expected_inputs[path][0] == "dir":
                                handle = _acquire_downgrade_lock(out_dir, restore_request=restore_req is not None)
                                if handle is not None:
                                    current_lock.callback(handle.close)
                            _revalidate_candidate(candidate, expected_inputs.get(path))
                        except (OSError, ValueError) as exc:
                            current_lock.close()
                            unrolled = rollback(written_jobs)
                            messages = [f"job {jid}: {_downgrade_message('downgrade_revalidation_failed', detail=exc)}"]
                            if unrolled:
                                messages.append(_downgrade_message("downgrade_rollback_incomplete", jobs=", ".join(unrolled)))
                            return len(unrolled), unrolled, messages
                    try:
                        # Back up both files before changing either. Include the
                        # expected write so rollback also handles errors after replace.
                        orig_rec_text = _safe_read_backup_text(path) if updated != record else None
                        orig_req_text = (
                            _safe_read_backup_text(restore_req[0], out_dir=out_dir, inputs_name="request.json")
                            if restore_req is not None else None
                        )
                        if orig_rec_text is not None:
                            job_backups.append((path, orig_rec_text, json.dumps(updated, ensure_ascii=False, indent=2), None, None))
                            write_json(path, updated)
                        if orig_rec_text is not None or restore_req is not None:
                            control.fsync_directory(path.parent)
                        if restore_req is not None and orig_req_text is not None:
                            req_path, req_doc, restore_op = restore_req
                            restored = dict(req_doc)
                            if restore_op is not None:
                                restored["operation"] = restore_op
                            restored.pop("_restore_operation", None)
                            restored.pop("drain_only", None)
                            restored.pop("drain_no_assemble", None)
                            written_text = json.dumps(restored, ensure_ascii=False, indent=2)
                            job_backups.append((req_path, orig_req_text, written_text, out_dir, expected_inputs.get(path)))
                            write_json(req_path, restored)
                            control.fsync_directory(req_path.parent)
                    except BaseException:
                        current_lock.close()
                        rollback([*written_jobs, (jid, job_backups)])
                        raise
                if job_backups:
                    written_jobs.append((jid, job_backups))
            converted_ids.append(jid)
        if written_jobs:
            blockers = historical_lock_changes()
            if blockers:
                unrolled = rollback(written_jobs)
                if unrolled:
                    blockers.append(_downgrade_message("downgrade_rollback_incomplete", jobs=", ".join(unrolled)))
                return len(unrolled), unrolled, blockers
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
