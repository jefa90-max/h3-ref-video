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
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from h3ref import config, control  # noqa: E402
from workbench.instance import single_instance  # noqa: E402
from workbench.jobs import ACTIVE_STATUSES, _pid_reused, _posix_group_alive, _safe_read_json_dict, _safe_read_state_json_dict, process_alive, worker_locked, write_json  # noqa: E402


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
        if not jobs_dir.is_dir():
            return 0, [], []

        candidates: list[tuple[Path, dict]] = []
        blockers: list[str] = []

        for path in sorted(jobs_dir.glob("*.json")):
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
            if out_dir and os.name != "nt" and worker_locked(str(out_dir)):
                blockers.append(f"job {jid}: POSIX worker.lock is still held in {out_dir}")
                continue
            if os.name != "nt" and status == "interrupted" and not pid_reused and _posix_group_alive(pid):
                blockers.append(f"job {jid}: POSIX orphan worker process group pid={pid} is still alive")
                continue
            has_posix_lock = bool(os.name != "nt" and out_dir and (out_dir / "inputs" / "worker.lock").exists())
            skip_posix_pid = os.name != "nt" and (status in ("interrupted", "stopped") or has_posix_lock)
            if not skip_posix_pid and not pid_reused and pid and pid != os.getpid() and process_alive(pid):
                blockers.append(f"job {jid}: worker pid={pid} is still alive")
                continue

            if record.get("kind") == "film":
                try:
                    out_is_dir = bool(out_dir is not None and out_dir.is_dir())
                except OSError:
                    out_is_dir = False
                if not out_is_dir:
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
                        if (
                            (record.get("has_unsettled_tasks") or record.get("state_unreadable") or legacy_untracked)
                            and (safe_st is None or not safe_st.exists())
                        ):
                            blockers.append(
                                f"job {jid}: output_dir exists ({out_dir}) without state.json while record flags unsettled or unreadable state; inspect before downgrading"
                            )
                            continue
                        if (
                            record.get("has_unsettled_tasks")
                            and record.get("operation") == "frame"
                            and (safe_fe is None or not safe_fe.exists())
                        ):
                            blockers.append(
                                f"job {jid}: output_dir exists ({out_dir}) without inputs/frame-edit.json while record flags unsettled frame task; inspect before downgrading"
                            )
                            continue
                        if (
                            record.get("has_unsettled_tasks")
                            and record.get("operation") == "segment"
                            and (safe_se is None or not safe_se.exists())
                        ):
                            blockers.append(
                                f"job {jid}: output_dir exists ({out_dir}) without inputs/segment-edit.json while record flags unsettled segment task; inspect before downgrading"
                            )
                            continue

            if status in ("paused", "stopped"):
                candidates.append((path, record))

        if blockers:
            return 0, [], blockers

        converted_ids: list[str] = []
        for path, record in candidates:
            updated = dict(record)
            updated["status"] = "interrupted"
            updated.pop("pid", None)
            if not dry_run:
                write_json(path, updated)
            converted_ids.append(str(updated.get("id") or path.stem))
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
    if blockers:
        print("Refused downgrade conversion; resolve the following items first:", file=sys.stderr)
        for item in blockers:
            print(f"  - {item}", file=sys.stderr)
        return 1
    action = "Would convert" if args.dry_run else "Converted"
    if count:
        print(f"{action} {count} job record(s) to status='interrupted': {', '.join(ids)}")
    else:
        print("No paused/stopped job records require conversion; storage is ready for downgrade.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
