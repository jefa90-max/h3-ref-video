"""Review, regenerate one clip, and assemble saved clips without rerunning the film."""
import copy
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from h3ref import comfy, config, control, film, frames, media
from h3ref.i18n import use_lang
from .i18n import InputError, message
from .inputs import plan_film
from .jobs import write_json
from .inputs import film_refs
from .storyboard import read_json, read_json_safe as _storyboard_read_json_safe

_REVISION_RE = control.REVISION_RE


_CLIPLESS_STALE_FIELDS = (
    'task', 'provider', 'comfyui_url', 'comfyui_key_fp', 'live_progress', 'terminal_failed',
    'submission_unknown', 'submitted', 'phase', 'seed', 'file', 'billed_task',
    'error_code', 'attempt_blocked',
)


def _finite_metric(value):
    return frames.finite_nonnegative_number(value)


def _probe_video_duration(path: Path) -> float:
    try:
        return media.duration(path, require_video=True)
    except subprocess.CalledProcessError as exc:
        if not film.is_corrupt_media_tail_error(exc):
            raise
        return 0.0


def _is_drain_only(request) -> bool:
    return bool(request.get("drain_only") or os.environ.get("H3_DRAIN_ONLY") == "1")


def _valid_segment_number(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _valid_revision(value):
    return control.valid_revision(value)


def _read_json_safe(path, default):
    return _storyboard_read_json_safe(path, default, reader=read_json)


def _read_staged_segment(out, pending, index, context=None):
    """Safely read staged segment record from inputs/segment-<rev>/state.json; returns (record_dict, bad)."""
    if not isinstance(pending, dict) or not pending:
        return {}, False
    revision = pending.get('revision')
    state_path = control.safe_staged_state_path(out, revision)
    if state_path is None:
        if context is not None:
            context['state_unreadable'] = True
        return {}, True
    staged_doc, staged_bad = _read_json_safe(state_path, {})
    raw_segs = staged_doc.get('segs') if isinstance(staged_doc, dict) else None
    if staged_bad or (raw_segs is not None and not isinstance(raw_segs, dict)):
        if context is not None:
            context['state_unreadable'] = True
        return {}, True
    staged_segs = raw_segs or {}
    raw_rec = staged_segs.get(index)
    if raw_rec is not None and not isinstance(raw_rec, dict):
        if context is not None:
            context['state_unreadable'] = True
        return {}, True
    return raw_rec or {}, False


def staged_download_available(out, pending, staged, number):
    if not isinstance(pending, dict) or not isinstance(staged, dict) or staged.get("terminal_failed"):
        return False
    staged_dir = control.safe_staged_dir(out, pending.get("revision")) if out is not None else None
    return bool(staged_dir is not None and film.video_download_recorded(staged)
                and has_local_clip(staged_dir, f"clips/seg{number}.mp4"))


def staged_clip_ready(pending, staged, *, out_dir=None):
    """Return True when an unapplied staged segment already has a publishable generated clip."""
    if not isinstance(pending, dict) or not pending or pending.get('applied'):
        return False
    if not isinstance(staged, dict) or staged.get("terminal_failed") or not film.video_download_recorded(staged):
        return False
    if not (pending.get('publishing') or pending.get('generated') or staged.get('file')):
        return False
    if out_dir is None:
        return True
    number = pending.get('number')
    staged_dir = control.safe_staged_dir(out_dir, pending.get('revision'))
    return bool(_valid_segment_number(number) and staged_dir is not None
                and has_local_clip(staged_dir, f'clips/seg{number}.mp4')
                and has_local_clip(staged_dir, f'clips/seg{number}-last.jpg'))


def staged_task_unresolved(staged, *, staged_dir, number):
    return task_unresolved(staged, out_dir=staged_dir, clip_path=f'clips/seg{number}.mp4') or bool(
        staged.get('task') and not staged.get('terminal_failed')
        and not has_local_clip(staged_dir, f'clips/seg{number}-last.jpg')
    )


def _staged_edit_requires_recovery(pending, staged, *, out, demo=False):
    staged_dir = control.safe_staged_dir(out, pending.get('revision'))
    number = pending['number']
    return bool(
        staged_dir is None or _staged_publication_pending(pending, staged)
        or (staged.get('submission_unknown') and not staged.get('task'))
        or staged_task_unresolved(staged, staged_dir=staged_dir, number=number)
        or _staged_clip_uncommitted(staged, staged_dir=staged_dir, number=number, demo=demo)
    )


def _staged_publication_pending(pending, staged):
    return bool(pending.get('publishing') or (pending.get('generated') and not staged.get('terminal_failed')))


def _staged_clip_uncommitted(staged, *, staged_dir=None, number=None, demo=False):
    if staged.get('terminal_failed'):
        return False
    if staged.get('file') or film.video_download_recorded(staged):
        return True
    if demo:
        return False
    return _has_staged_billing(
        staged, has_staged_clip=staged_dir is not None
        and _has_possible_clip(staged_dir, f'clips/seg{number}.mp4'),
    )


def pending_edit_locked(request, context):
    pending = context.get('pending') or {}
    if not pending or pending.get('applied'):
        return False
    # Load staged data even if the edit no longer matches the live segment.
    if not _valid_segment_number(pending.get('number')):
        context['state_unreadable'] = True
        return False
    attempt_record(request, context, pending.get('number'))
    return _staged_edit_requires_recovery(
        pending, context.get('staged') or {}, out=Path(request['output_dir']), demo=request.get('demo'),
    )


def clip_version(path, out):
    target = Path(path)
    if control.is_reparse_or_symlink(target):
        return None
    try:
        st = os.lstat(target)
        if not stat.S_ISREG(st.st_mode) or not st.st_size:
            return None
        if not target.resolve().is_relative_to(Path(out).resolve()):
            return None
    except OSError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}"


def read_context(request):
    """One immutable read context per snapshot, including an interrupted publication."""
    out = Path(request['output_dir'])
    state_path = control.safe_output_child(out, 'state.json')
    seg_edit_path = control.safe_inputs_child(out, 'segment-edit.json')
    rw_path = control.safe_inputs_child(out, 'prompt-rewrite.json')
    pending_stamp = (
        clip_version(seg_edit_path, out) if seg_edit_path is not None else None,
        clip_version(rw_path, out) if rw_path is not None else None,
    )
    if state_path is None:
        raw_state, state_bad = {'frames': {}, 'segs': {}}, True
    else:
        raw_state, state_bad = _read_json_safe(state_path, {'frames': {}, 'segs': {}})
    state = raw_state if isinstance(raw_state, dict) else {'frames': {}, 'segs': {}}
    unreadable = bool(state_bad)
    if state.get('frames') is not None and not isinstance(state.get('frames'), dict):
        unreadable = True
        state = {**state, 'frames': {}}
    elif not isinstance(state.get('frames'), dict):
        state = {**state, 'frames': {}}
    if state.get('segs') is not None and not isinstance(state.get('segs'), dict):
        unreadable = True
        state = {**state, 'segs': {}}
    elif not isinstance(state.get('segs'), dict):
        state = {**state, 'segs': {}}
    if seg_edit_path is None:
        raw_pending, pending_bad = {}, True
    else:
        raw_pending, pending_bad = _read_json_safe(seg_edit_path, {})
    pending = raw_pending if isinstance(raw_pending, dict) else {}
    unreadable = unreadable or bool(pending_bad)
    if rw_path is None:
        raw_prompt_rw, rw_bad = {}, True
    else:
        raw_prompt_rw, rw_bad = _read_json_safe(rw_path, {})
    prompt_rewrite = raw_prompt_rw if isinstance(raw_prompt_rw, dict) else {}
    unreadable = unreadable or bool(rw_bad)
    raw_segs_map = state.get('segs') or {}
    records = {k: v for k, v in raw_segs_map.items() if isinstance(v, dict)}
    if len(records) != len(raw_segs_map):
        unreadable = True
    pending_num = pending.get('number') if _valid_segment_number(pending.get('number')) else 0
    if pending and not pending.get('applied'):
        if not pending_num or not _valid_revision(pending.get('revision')):
            unreadable = True
    current = records.get(str(pending_num - 1), {}) if pending_num >= 1 else {}
    if pending.get('applied'):
        publication_current = bool(pending.get('active') and current.get('revision') == pending.get('revision'))
    else:
        publication_current = (not pending.get('active')
                               or current.get('revision') == pending.get('revision')
                               or frames._strict_value_equal(current, pending.get('previous')))
    if pending.get('publishing') and not pending.get('applied') and pending_num >= 1 and isinstance(pending.get('previous'), dict):
        records[str(pending_num - 1)] = pending['previous']
    elif pending.get('publishing') and pending.get('applied') and isinstance(pending.get('active'), dict) and publication_current and pending_num >= 1:
        records[str(pending_num - 1)] = pending['active']
    return {'pending_stamp': pending_stamp, 'state': state, 'records': records, 'pending': pending, 'prompt_rewrite': prompt_rewrite, 'publication_current': publication_current, 'state_unreadable': unreadable, 'automatic': {}, 'path_versions': {}, 'file_versions': {}}


_ROOT_ARTIFACT_NAMES = frozenset(("film.mp4", "clip.mp4", "report.md", "plan.json", "prompt.h3.txt"))
_FOLDER_ARTIFACT_SUFFIXES = {
    "frames": frozenset((".png", ".jpg", ".jpeg", ".webp")),
    "clips": frozenset((".mp4", ".jpg", ".jpeg", ".png", ".webp")),
    "prompts": frozenset((".txt",)),
}


def is_safe_artifact_name(name) -> bool:
    """Return True only for whitelisted root artifacts or safe two-part folder artifacts with allowed suffixes."""
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name or name.startswith("/"):
        return False
    if name in _ROOT_ARTIFACT_NAMES:
        return True
    path = Path(name)
    if path.is_absolute():
        return False
    parts = path.parts
    if len(parts) != 2 or parts[0] not in _FOLDER_ARTIFACT_SUFFIXES:
        return False
    leaf = parts[1]
    if name != f"{parts[0]}/{leaf}" or leaf.startswith("."):
        return False
    return Path(leaf).suffix.lower() in _FOLDER_ARTIFACT_SUFFIXES[parts[0]]


def is_safe_pending_artifact_key(name) -> bool:
    """Return True only for safe two-part relative artifact keys under clips/ or prompts/ with allowed suffixes."""
    if not is_safe_artifact_name(name):
        return False
    parts = Path(name).parts
    return len(parts) == 2 and parts[0] in ("clips", "prompts")


def is_safe_output_artifact_path(out: Path | str, name: str) -> Path | None:
    """Resolve an output artifact strictly inside its intended subfolder without symlinks or junctions."""
    if not is_safe_artifact_name(name):
        return None
    root = Path(out)
    if control._has_symlink_ancestor(root) or control.is_reparse_or_symlink(root):
        return None
    try:
        root_resolved = root.resolve()
        if name in _ROOT_ARTIFACT_NAMES:
            cand = root / name
            if control.is_reparse_or_symlink(cand):
                return None
            resolved = cand.resolve()
            if resolved != root_resolved / name:
                return None
            return resolved
        folder, leaf = Path(name).parts
        folder_path = root / folder
        if control.is_reparse_or_symlink(folder_path):
            return None
        folder_resolved = folder_path.resolve()
        if folder_resolved != root_resolved / folder:
            return None
        cand = folder_path / leaf
        if control.is_reparse_or_symlink(cand):
            return None
        resolved = cand.resolve()
        if resolved != folder_resolved / leaf:
            return None
        return resolved
    except OSError:
        return None


def is_safe_staged_artifact_path(out: Path | str, revision, candidate_path, expected_key: str) -> Path | None:
    """Validate that a pending files previous/next path stays inside inputs/segment-<rev>/ without symlinks."""
    if not is_safe_pending_artifact_key(expected_key):
        return None
    if not isinstance(candidate_path, str) or not candidate_path or "\x00" in candidate_path:
        return None
    staged_dir = control.safe_staged_dir(out, revision)
    if staged_dir is None:
        return None
    cand = Path(candidate_path)
    expected_suffix = Path(expected_key).suffix.lower()
    if cand.suffix.lower() != expected_suffix or cand.name.startswith("."):
        return None
    if control.is_reparse_or_symlink(cand) or control.is_reparse_or_symlink(cand.parent):
        return None
    try:
        resolved = cand.resolve()
        if not resolved.is_relative_to(staged_dir):
            return None
        if resolved.parent == staged_dir:
            return resolved
        if resolved.parent in (staged_dir / "clips", staged_dir / "prompts"):
            sub_raw = staged_dir / resolved.parent.name
            if control.is_reparse_or_symlink(sub_raw):
                return None
            return resolved
    except OSError:
        return None
    return None


def artifact_context(out):
    out = Path(out)
    seg_edit_path = control.safe_inputs_child(out, 'segment-edit.json')
    pending, _ = _read_json_safe(seg_edit_path, {}) if seg_edit_path is not None else ({}, True)
    if isinstance(pending, dict) and isinstance(pending.get('files'), dict):
        raw_files = pending.get('files')
        pending = dict(pending)
        revision = pending.get('revision')
        sanitized = dict(raw_files)
        for k, v in raw_files.items():
            if not is_safe_pending_artifact_key(k) or not isinstance(v, dict):
                continue
            entry = dict(v)
            for field in ('previous', 'next'):
                raw_val = v.get(field)
                if raw_val is not None:
                    safe_val = is_safe_staged_artifact_path(out, revision, raw_val, k)
                    entry[field] = str(safe_val) if safe_val is not None else None
                    if safe_val is None:
                        entry['_invalid_target'] = True
            sanitized[k] = entry
        pending['files'] = sanitized
    publication_current = True
    if pending.get('publishing'):
        state, _ = _read_json_safe(out / 'state.json', {'frames': {}, 'segs': {}})
        segs = state.get('segs') if isinstance(state.get('segs'), dict) else {}
        pending_num = pending.get('number') if _valid_segment_number(pending.get('number')) else 0
        current = segs.get(str(pending_num - 1), {}) if pending_num >= 1 else {}
        if not isinstance(current, dict):
            current = {}
        if pending.get('applied'):
            publication_current = bool(pending.get('active') and current.get('revision') == pending.get('revision'))
        else:
            publication_current = (not pending.get('active')
                                   or current.get('revision') == pending.get('revision')
                                   or frames._strict_value_equal(current, pending.get('previous')))
    return {'pending': pending, 'publication_current': publication_current, 'file_versions': {}}


def pending_superseded(active, pending, staged, *, out, number):
    if not isinstance(pending, dict) or not pending or pending.get('applied'):
        return False
    active = active if isinstance(active, dict) else {}
    staged = staged if isinstance(staged, dict) else {}
    raw_prev = pending.get('previous')
    prev = raw_prev if isinstance(raw_prev, dict) else {}
    archived = active.get('unapplied_edit')
    if (not staged and isinstance(archived, dict) and pending.get('revision')
            and archived.get('revision') == pending['revision']):
        return True
    if active.get('revision') != prev.get('revision'):
        return True
    has_snapshot = not prev or set(prev.keys()) != {'revision'}
    reconciled_terminal = bool(staged.get('terminal_failed') and active.get('terminal_failed') and active.get('task') == staged.get('task'))
    if not failed_staged_billing_transferred(active, pending, staged):
        expected_billing = prev
        if reconciled_terminal:
            expected_billing = dict(prev)
            if expected_billing.get('file') and expected_billing.get('cny') is None:
                expected_billing['billing_complete'] = False
            film.collapse_prior_billing(expected_billing, segment=True)
            expected_billing['billed_task'] = None
        fields = ("cny", "coins", "run_s", "prior_cny", "prior_coins", "prior_run_s",
                  "billed_task", "billed_edit_revision", "unconfirmed_billing")
        if (any(not frames._strict_value_equal(active.get(field), expected_billing.get(field)) for field in fields)
                or any(not frames._strict_value_equal(active.get(field, True), expected_billing.get(field, True))
                       for field in ("billing_complete", "prior_billing_complete"))):
            return True
    active_task = active.get('task')
    active_unknown = bool(active.get('submission_unknown') and not active_task)
    if active_unknown and not (prev.get('submission_unknown') and not prev.get('task')):
        return True
    if (not has_snapshot and active_task is not None and not active.get('terminal_failed')
            and not film.video_download_recorded(active)):
        return True
    if (
        (active_unknown or task_unresolved(active, out_dir=out, clip_path=f'clips/seg{number}.mp4'))
        and not _staged_edit_requires_recovery(pending, staged, out=out)
    ):
        return True
    if active_task is not None and has_snapshot and active_task != prev.get('task') and not reconciled_terminal:
        return True
    if active_task is None and 'task' in prev and prev.get('task') is not None and not reconciled_terminal:
        return True
    if has_snapshot and bool(active.get('file')) != bool(prev.get('file')) and not (reconciled_terminal and not active.get('file')):
        return True
    if has_snapshot and bool(active.get('terminal_failed')) != bool(prev.get('terminal_failed')) and not reconciled_terminal:
        return True
    expected_zh = (
        staged['zh'] if 'zh' in staged
        else (prev.get('zh', '') if (pending.get('prompt_format') == 'h3' and pending.get('preserve_paired_source'))
              else ('' if pending.get('prompt_format') == 'h3' else pending.get('prompt', '')))
        if ('prompt_override' not in staged and pending.get('explicit_prompt') and pending.get('prompt_format') in ('source', 'h3'))
        else prev.get('zh')
    )
    active_override = active.get('prompt_override')
    active_source = '' if (isinstance(active_override, dict) and active_override.get('format') == 'h3') else active.get('zh')
    if active_source and 'zh' in prev and active_source != prev.get('zh') and not (reconciled_terminal and active_source == expected_zh):
        return True
    expected_h3 = (
        staged['h3'] if 'h3' in staged
        else (pending.get('prompt', '') if pending.get('prompt_format') == 'h3'
              else (None if not pending.get('reuse_h3') and pending.get('prompt', '') != prev.get('zh') else prev.get('h3')))
        if ('prompt_override' not in staged and pending.get('explicit_prompt') and pending.get('prompt_format') in ('source', 'h3'))
        else prev.get('h3')
    )
    active_h3 = active.get('h3')
    if active_h3 and 'h3' in prev and active_h3 != prev.get('h3') and not (reconciled_terminal and active_h3 == expected_h3):
        return True
    if 'zh' in prev and active.get('prompt_override') != prev.get('prompt_override') and not reconciled_terminal:
        return True
    return False


def failed_staged_billing_transferred(live, pending, staged):
    if not staged.get('terminal_failed'):
        return False
    archived = live.get('unapplied_edit')
    pending_rev = pending.get('revision')
    return bool(pending_rev and (live.get('billed_edit_revision') == pending_rev
                                or archived == {'revision': pending_rev}))


def _has_staged_billing(staged, *, has_staged_clip: bool = False):
    return (has_staged_clip or staged.get('billing_complete', True) is not True or bool(staged.get('file'))
            or film.has_prior_billing(staged)
            or any(staged.get(field) is not None for field in ('cny', 'coins', 'run_s')))


def _has_possible_clip(out, clip_path):
    try:
        return control.require_nonempty_regular_file(out, clip_path)
    except OSError:
        return True


def _invalid_segment_metrics(record):
    return any(record.get(field) is not None and frames.finite_nonnegative_number(record[field]) is None
               for field in ('cny', 'coins', 'run_s'))


def _transfer_failed_staged_billing(live, pending, staged, *, out=None):
    revision = pending.get('revision')
    clip_path = f"clips/seg{pending.get('number')}.mp4"
    staged_dir = control.safe_staged_dir(out, revision) if out is not None else None
    has_staged_clip = out is not None and (staged_dir is None or _has_possible_clip(staged_dir, clip_path))
    if (not _has_staged_billing(staged, has_staged_clip=has_staged_clip)
            or (revision and live.get('revision') == revision)
            or failed_staged_billing_transferred(live, pending, staged)):
        return False

    has_live_clip = _has_possible_clip(out, clip_path) if out is not None else bool(live.get('file'))
    unrecorded_task = (film._segment_task_unresolved(live, job_dir=out, clip_path=clip_path)
                       and not film.video_download_recorded(live))
    committed_legacy_clip = has_live_clip and not unrecorded_task and not live.get('file')
    previous = {**live, 'file': live.get('file') or (clip_path if committed_legacy_clip else None)}
    incoming = dict(staged)
    if has_staged_clip and not incoming.get('file'):
        incoming['file'] = clip_path
    film.collapse_prior_billing(incoming, segment=True)
    raw_previous = dict(previous)
    film.collapse_prior_billing(previous, segment=True, has_output=has_live_clip and not unrecorded_task)
    if _invalid_segment_metrics(live) or (committed_legacy_clip and live.get('cny') is None):
        previous['billing_complete'] = False
    if _invalid_segment_metrics(incoming):
        incoming['billing_complete'] = False
    totals = film.accumulate_billing(previous, incoming, segment=True)
    if film.has_prior_billing(live):
        live.update({f'prior_{field}': value for field, value in totals.items()})
    pending_billing = live.get('unconfirmed_billing')
    if isinstance(pending_billing, dict):
        matching_task = bool(pending_billing.get('task') and pending_billing['task'] == live.get('task'))
        prior_previous = {**raw_previous, 'billing_complete': (
            (matching_task or live.get('billing_complete', True) is True) and not _invalid_segment_metrics(live)
        )}
        if matching_task and not committed_legacy_clip:
            prior_previous.update(file=None, downloaded=False)
        film.collapse_prior_billing(prior_previous, segment=True)
        if committed_legacy_clip and live.get('cny') is None:
            prior_previous['billing_complete'] = False
        prior = pending_billing.get('prior')
        prior_totals = film.accumulate_billing(prior_previous, incoming, segment=True)
        prior_complete = pending_billing.get('prior_complete') is True and prior_totals['billing_complete']
        pending_billing = dict(pending_billing)
        if isinstance(prior, dict):
            prior_merged = film.accumulate_billing(prior, incoming, segment=True)
            merged_complete = prior_merged.pop('billing_complete')
            prior_complete = prior_complete and merged_complete and not _invalid_segment_metrics(prior)
            pending_billing['prior'] = prior_merged
        live['unconfirmed_billing'] = {
            **pending_billing,
            'prior_complete': prior_complete,
        }
    live.update(totals)
    if not has_live_clip or unrecorded_task:
        live['file'] = None
    return True


def _mark_failed_staged_billing(live, pending, staged, *, out=None):
    if staged.get('terminal_failed') and _transfer_failed_staged_billing(live, pending, staged, out=out):
        revision = pending.get('revision')
        if isinstance(revision, str) and revision:
            live['billed_edit_revision'] = revision
        live['unapplied_edit'] = {'revision': revision}
        return True
    return False


def _archive_segment_edit(live, pending, staged):
    live['unapplied_edit'] = {
        'revision': pending.get('revision'),
        'prompt': pending.get('prompt'),
        'prompt_format': pending.get('prompt_format'),
        'error': pending.get('error') or staged.get('error'),
        'attempt_error': pending.get('attempt_error'),
    }


def _visible_unapplied_edit(record):
    edit = record.get('unapplied_edit')
    return edit if isinstance(edit, dict) and edit.keys() != {'revision'} else {}


def _clear_clipless_attempt(record):
    if record.get('file') and record.get('cny') is None:
        record['billing_complete'] = False
    for field in _CLIPLESS_STALE_FIELDS:
        record.pop(field, None)
    record["file"] = None
    film.collapse_prior_billing(record, segment=True)


def _reconcile_failed_clipless_segment(live, pending, staged, *, out=None):
    _mark_failed_staged_billing(live, pending, staged, out=out)
    if live.get('file') and live.get('cny') is None:
        live['billing_complete'] = False
    film.collapse_prior_billing(live, segment=True)
    for field in ('attempt_blocked', 'live_progress', 'phase'):
        live.pop(field, None)
    for field in ('provider', 'comfyui_url', 'comfyui_key_fp'):
        if staged.get(field):
            live[field] = staged[field]
        else:
            live.pop(field, None)
    billed_task = staged.get('task') if frames.finite_nonnegative_number(staged.get('cny')) is not None else None
    live.update(terminal_failed=True, task=staged.get('task'), billed_task=billed_task,
                file=None, error=staged.get('error') or pending.get('error'))


def preview_reconciled_segments(out, records=None, *, keep_pending=False, supersede=False, drain_siblings=False, demo=False):
    out = Path(out)
    if records is None:
        state_path = control.safe_output_child(out, 'state.json')
        if state_path is None:
            return {}, False, False
        raw_state, state_bad = _read_json_safe(state_path, {'segs': {}})
        if state_bad or not isinstance(raw_state, dict):
            return {}, False, False
        raw_segs = raw_state.get('segs')
        if raw_segs is not None and (not isinstance(raw_segs, dict) or any(
            not isinstance(key, str) or not isinstance(record, dict) for key, record in raw_segs.items()
        )):
            return {}, False, False
        base_records = dict(raw_segs or {})
    else:
        base_records = dict(records)
    pending_path = control.safe_inputs_child(out, 'segment-edit.json')
    if pending_path is None:
        return base_records, False, False
    pending, pending_bad = _read_json_safe(pending_path, {})
    if pending_bad or not pending or pending.get('applied'):
        return base_records, False, False
    number = pending.get('number')
    if not _valid_segment_number(number):
        return base_records, False, False
    index = str(number - 1)
    staged, staged_bad = _read_staged_segment(out, pending, index)
    if staged_bad or _staged_edit_requires_recovery(pending, staged, out=out, demo=demo):
        return base_records, False, False
    clip_name = f'clips/seg{number}.mp4'
    has_clip = has_local_clip(out, clip_name)
    raw_rec = base_records.get(index)
    rec = dict(raw_rec) if isinstance(raw_rec, dict) else {}
    changed = False
    should_unlink = not keep_pending
    superseded = pending_superseded(rec, pending, staged, out=out, number=number)

    def apply_prompt_fields():
        nonlocal changed
        prior_zh = rec.get('zh')
        for key in ('zh', 'h3', 'h3_source', 'h3_reference_version', 'prompt_override', 'pics', 'reference_images'):
            if key in staged:
                rec[key] = staged[key]
                changed = True
        if 'prompt_override' not in staged and pending.get('explicit_prompt') and pending.get('prompt_format') in ('source', 'h3'):
            fmt = pending['prompt_format']
            prompt_text = pending.get('prompt', '')
            prev_snap = pending.get('previous') or {}
            if fmt == 'h3' and pending.get('preserve_paired_source'):
                paired_zh = prev_snap.get('zh', prior_zh or '')
                rec.update(zh=paired_zh, h3=prompt_text, h3_source=paired_zh)
                if prev_snap.get('prompt_override'):
                    rec['prompt_override'] = prev_snap['prompt_override']
                else:
                    rec.pop('prompt_override', None)
            elif fmt == 'h3':
                rec.update(zh='', h3=prompt_text, h3_source=None)
                rec['prompt_override'] = {'format': fmt, 'text': prompt_text, 'source_version': pending.get('source_version')}
            else:
                if 'h3' not in staged and not pending.get('reuse_h3') and prompt_text != prior_zh:
                    rec.update(h3=None, h3_source=None)
                rec['zh'] = prompt_text
                baseline_zh = prev_snap.get('zh') or pending.get('automatic_source', '')
                if prompt_text != baseline_zh or prev_snap.get('prompt_override'):
                    rec['prompt_override'] = {'format': fmt, 'text': prompt_text, 'source_version': pending.get('source_version')}
            changed = True

    rec_locked_live = task_unresolved(rec, out_dir=out, clip_path=clip_name) or (
        rec.get('submission_unknown') and not rec.get('task')
    )
    if supersede or superseded:
        changed = _mark_failed_staged_billing(rec, pending, staged, out=out)
        pending_rev = pending.get('revision')
        marker = {'revision': pending_rev}
        archived = rec.get('unapplied_edit')
        matching_archive = bool(pending_rev) and isinstance(archived, dict) and archived.get('revision') == pending_rev
        if matching_archive and failed_staged_billing_transferred(rec, pending, staged):
            if archived != marker:
                rec['unapplied_edit'] = marker
                changed = True
        elif supersede or matching_archive:
            changed |= rec.pop('unapplied_edit', None) is not None
        if supersede:
            changed |= rec.pop('attempt_blocked', None) is not None
        if supersede and not superseded and not rec_locked_live and (
            staged.get('prompt_override') or (pending.get('explicit_prompt') and pending.get('prompt_format') in ('source', 'h3'))
        ):
            apply_prompt_fields()
        should_unlink = True
    elif not has_clip:
        if rec_locked_live:
            changed = _mark_failed_staged_billing(rec, pending, staged, out=out)
            should_unlink = True
        else:
            apply_prompt_fields()
            if staged.get('terminal_failed'):
                _reconcile_failed_clipless_segment(rec, pending, staged, out=out)
                changed = True
            elif not staged.get('task') and not staged.get('submission_unknown'):
                before = dict(rec)
                _clear_clipless_attempt(rec)
                changed |= rec != before
                err = staged.get('error') or pending.get('error')
                if err:
                    rec['error'] = err
                    if drain_siblings:
                        rec['attempt_blocked'] = True
                    changed = True
                elif rec.pop('error', None) is not None:
                    changed = True
            elif staged.get('error') or pending.get('error'):
                rec['error'] = staged.get('error') or pending.get('error')
                changed = True
            should_unlink = (not keep_pending) if staged.get('terminal_failed') else True
        if not failed_staged_billing_transferred(rec, pending, staged) or (
            not rec_locked_live and rec.get('task') and rec.get('billed_task') == staged.get('task')
        ):
            changed |= rec.pop('unapplied_edit', None) is not None
    elif not keep_pending:
        if staged.get('terminal_failed'):
            _mark_failed_staged_billing(rec, pending, staged, out=out)
        _archive_segment_edit(rec, pending, staged)
        changed = True
        should_unlink = True
    elif staged.get('terminal_failed'):
        changed = _mark_failed_staged_billing(rec, pending, staged, out=out)
    if changed:
        base_records[index] = rec
    return base_records, changed, should_unlink


def _sync_reconciled_prompt_files(out: Path, prior_segs: dict, next_records: dict):
    for idx_key, new_rec in next_records.items():
        old_rec = prior_segs.get(idx_key) or {}
        seg_num = int(idx_key) + 1
        clipless_changed = not has_local_clip(out, f'clips/seg{seg_num}.mp4') and new_rec != old_rec
        if 'h3' in new_rec and new_rec['h3'] is None and ('h3' not in old_rec or old_rec.get('h3') is not None):
            control.safe_unlink_child(out / 'prompts', f'seg{seg_num}.h3.txt')
        if 'zh' in new_rec and isinstance(new_rec['zh'], str) and ('zh' not in old_rec or new_rec['zh'] != old_rec.get('zh') or clipless_changed):
            _write_text_atomic(out / 'prompts' / f'seg{seg_num}.zh.txt', new_rec['zh'])
        if isinstance(new_rec.get('h3'), str) and new_rec['h3'] and (new_rec['h3'] != old_rec.get('h3') or clipless_changed):
            _write_text_atomic(out / 'prompts' / f'seg{seg_num}.h3.txt', new_rec['h3'])


def reconcile_pending_segment(out, *, keep_pending=False, supersede=False, drain_siblings=False,
                              defer_unlink: bool = False, demo=False) -> bool:
    out = Path(out)
    film._recover_redo_backups(out, out / 'state.json')
    next_records, changed, should_unlink = preview_reconciled_segments(
        out, keep_pending=keep_pending, supersede=supersede, drain_siblings=drain_siblings, demo=demo,
    )
    job = film.Job(out) if changed else None
    if job is not None:
        prior_segs = dict(job.state.get('segs') or {})
        job.state['segs'] = next_records
        job.save(durable=True)
        _sync_reconciled_prompt_files(out, prior_segs, next_records)
    if should_unlink and not defer_unlink:
        pending, _ = _read_json_safe(out / 'inputs' / 'segment-edit.json', {})
        control.safe_unlink_child(out / 'inputs', 'segment-edit.json')
        control.fsync_directory(out / 'inputs')
        pending_rev = pending.get('revision')
        if pending_rev and _valid_segment_number(pending.get('number')):
            index = str(pending['number'] - 1)
            marker = {'revision': pending_rev}
            if next_records.get(index, {}).get('unapplied_edit') == marker:
                if job is None:
                    job = film.Job(out)
                if isinstance(job.state.get('segs', {}).get(index), dict):
                    job.state['segs'][index].pop('unapplied_edit', None)
                    job.save(durable=True)
    return should_unlink


def _rewrite_baseline(record: dict) -> dict:
    return {
        'revision': record.get('revision'),
        'zh': record.get('zh'),
        'h3': record.get('h3'),
        'task': record.get('task'),
        'file': record.get('file'),
        'terminal_failed': bool(record.get('terminal_failed')),
        'submission_unknown': bool(record.get('submission_unknown')),
        'prompt_override': record.get('prompt_override'),
    }


def _rewrite_target_superseded(active: dict, item: dict, plan_revision: str | None = None) -> bool:
    prev = item.get('previous')
    if not isinstance(prev, dict):
        return False
    if plan_revision and active.get('revision') == plan_revision:
        return False
    return any((
        active.get('revision') != prev.get('revision'),
        active.get('zh') != prev.get('zh'),
        active.get('h3') != prev.get('h3'),
        active.get('task') != prev.get('task'),
        bool(active.get('file')) != bool(prev.get('file')),
        bool(active.get('terminal_failed')) != bool(prev.get('terminal_failed')),
        bool(active.get('submission_unknown')) != bool(prev.get('submission_unknown')),
        active.get('prompt_override') != prev.get('prompt_override'),
    ))


def _promote_source_into_record(rec: dict, prompt_text: str, *, request=None, context=None, number: int = 0) -> None:
    prior_zh = rec.get('zh')
    if prompt_text != prior_zh:
        rec.update(h3=None, h3_source=None)
    rec['zh'] = prompt_text
    if context is not None and number > 0:
        auto = automatic_inputs(request, number, context)
        if prompt_text != auto['source']:
            rec['prompt_override'] = {'format': 'source', 'text': prompt_text, 'source_version': auto['source_version']}
        else:
            rec.pop('prompt_override', None)
    else:
        rec['prompt_override'] = {'format': 'source', 'text': prompt_text, 'source_version': (rec.get('prompt_override') or {}).get('source_version')}
    rec.pop('unapplied_edit', None)


def preview_reconciled_prompt_rewrite(out, request=None, *, base_records=None, archive_single_except=None, redo_numbers=None, drain_siblings=False):
    out = Path(out)
    plan_data = read_json(out / 'inputs' / 'prompt-rewrite.json', {})
    records = (
        {k: dict(v) for k, v in base_records.items()}
        if base_records is not None
        else {k: dict(v) for k, v in read_json(out / 'state.json', {'segs': {}}).get('segs', {}).items()}
    )
    baseline_records = dict(records)
    context = read_context(request) if (request and request.get('film')) else None
    changed = False
    archived_numbers = set()
    if redo_numbers:
        for redo_num in sorted(redo_numbers):
            if redo_num <= 0:
                continue
            idx_key = str(redo_num - 1)
            rec = dict(records.get(idx_key) or {})
            if task_unresolved(rec, out_dir=out, clip_path=f'clips/seg{redo_num}.mp4') or (rec.get('submission_unknown') and not rec.get('task')):
                continue
            unapplied = rec.get('unapplied_edit') or {}
            unapplied_prompt = (unapplied.get('prompt') or '').strip() if unapplied.get('prompt_format') == 'source' else ''
            if unapplied_prompt:
                _promote_source_into_record(rec, unapplied_prompt, request=request, context=context, number=redo_num)
                records[idx_key] = rec
                changed = True
    unapplied_plan = bool(plan_data and not plan_data.get('applied') and archive_single_except is not None)
    if unapplied_plan and plan_data.get('mode') == 'single':
        completed = {int(x) for x in (plan_data.get('completed') or [])}
        targets = list(plan_data.get('targets') or [])
        errors = dict(plan_data.get('errors') or {})
        for item in targets:
            old_num = int(item.get('number', 0))
            if old_num in completed or old_num == archive_single_except or old_num <= 0:
                continue
            idx_key = str(old_num - 1)
            rec = dict(records.get(idx_key) or {})
            if _rewrite_target_superseded(baseline_records.get(idx_key, {}), item, plan_data.get('revision')):
                archived_numbers.add(old_num)
                continue
            clip_name = f'clips/seg{old_num}.mp4'
            if task_unresolved(rec, out_dir=out, clip_path=clip_name) or (rec.get('submission_unknown') and not rec.get('task')):
                continue
            has_clip = has_local_clip(out, clip_name)
            in_redo = bool(redo_numbers and old_num in redo_numbers)
            prompt_text = (item.get('prompt') or '').strip()
            if has_clip and not in_redo:
                rec['unapplied_edit'] = {
                    'revision': plan_data.get('revision'),
                    'prompt': item.get('prompt'),
                    'prompt_format': 'source',
                    'error': errors.get(str(old_num)),
                    'attempt_error': None,
                }
            else:
                if prompt_text:
                    _promote_source_into_record(rec, prompt_text, request=request, context=context, number=old_num)
                else:
                    rec.pop('unapplied_edit', None)
                if not rec.get('terminal_failed'):
                    err_val = errors.get(str(old_num))
                    if err_val:
                        rec['error'] = err_val
                    if drain_siblings:
                        rec['attempt_blocked'] = True
                        rec.setdefault('error', err_val or 'prompt rewrite incomplete')
            records[idx_key] = rec
            archived_numbers.add(old_num)
            changed = True
    if drain_siblings and unapplied_plan and request and request.get('film'):
        planned = plan_film(request['film']['shots'], enforce_limit=not _is_drain_only(request))
        has_blocker = any(
            not film.segment_download_complete(out, s['idx'], records.get(str(s['idx'])))
            and (
                (records.get(str(s['idx'])) or {}).get('terminal_failed')
                or ((records.get(str(s['idx'])) or {}).get('submission_unknown') and not (records.get(str(s['idx'])) or {}).get('task'))
                or (records.get(str(s['idx'])) or {}).get('attempt_blocked')
            )
            for s in planned
        )
        if not has_blocker:
            first_err = next((v for v in (plan_data.get('errors') or {}).values() if v), 'prompt rewrite incomplete')
            for s in planned:
                idx_key = str(s['idx'])
                rec = dict(records.get(idx_key) or {})
                clip_name = f"clips/seg{s['idx'] + 1}.mp4"
                clip_ok = film.segment_download_complete(out, s['idx'], rec)
                if not clip_ok and not task_unresolved(rec, out_dir=out, clip_path=clip_name):
                    rec['attempt_blocked'] = True
                    rec.setdefault('error', first_err)
                    records[idx_key] = rec
                    changed = True
                    break
    return records, changed, archived_numbers


def reconcile_pending_prompt_rewrite(out, request=None, *, clear_number=None, clear_all=False, archive_single_except=None, redo_numbers=None, drain_siblings=False):
    out = Path(out)
    film._recover_redo_backups(out, out / 'state.json')
    plan_path = out / 'inputs' / 'prompt-rewrite.json'
    plan_data = read_json(plan_path, {})
    if (not plan_data or plan_data.get('applied')) and not redo_numbers:
        if clear_all and plan_path.exists():
            control.safe_unlink_child(plan_path.parent, plan_path.name)
        return
    completed = {int(x) for x in (plan_data.get('completed') or [])}
    targets = list(plan_data.get('targets') or [])
    errors = dict(plan_data.get('errors') or {})
    next_records, changed, archived_numbers = preview_reconciled_prompt_rewrite(
        out, request, archive_single_except=archive_single_except, redo_numbers=redo_numbers, drain_siblings=drain_siblings,
    )
    if changed:
        job = film.Job(out)
        prior_segs = dict(job.state.get('segs') or {})
        job.state['segs'] = next_records
        job.save(durable=True)
        _sync_reconciled_prompt_files(out, prior_segs, next_records)
    if clear_all or not plan_data or plan_data.get('applied'):
        if clear_all and plan_path.exists():
            control.safe_unlink_child(plan_path.parent, plan_path.name)
        return
    remove_numbers = set(archived_numbers)
    if clear_number is not None:
        remove_numbers.add(clear_number)
    if remove_numbers:
        targets = [item for item in targets if int(item.get('number', 0)) not in remove_numbers]
        for removed in remove_numbers:
            errors.pop(str(removed), None)
        remaining = [item for item in targets if int(item.get('number', 0)) not in completed]
        if not remaining:
            control.safe_unlink_child(plan_path.parent, plan_path.name)
        else:
            plan_data['targets'] = targets
            plan_data['errors'] = errors
            write_json(plan_path, plan_data)


def file_version(path, out, context):
    key = str(path)
    if key not in context['file_versions']:
        context['file_versions'][key] = clip_version(path, out)
    return context['file_versions'][key]


def visible_file(out, name, context, version=None):
    safe_target = is_safe_output_artifact_path(out, name)
    if safe_target is None:
        return None
    pending = context['pending']
    raw_files = pending.get('files') if isinstance(pending, dict) else None
    if pending.get('publishing') and (
        not isinstance(raw_files, dict) or not raw_files
        or any(not is_safe_pending_artifact_key(key) or not isinstance(value, dict)
               or 'previous' not in value for key, value in raw_files.items())
    ):
        context['state_unreadable'] = True
        return None
    entry = raw_files.get(name) if isinstance(raw_files, dict) else None
    if not isinstance(entry, dict):
        entry = None
    revision = pending.get('revision') if isinstance(pending, dict) else None
    source = safe_target
    if entry and pending.get('publishing') and context['publication_current']:
        if entry.get('_invalid_target'):
            context['state_unreadable'] = True
            return None
        selected = entry.get('next') if pending.get('applied') else entry.get('previous')
        if selected is not None:
            safe_sel = is_safe_staged_artifact_path(out, revision, selected, name)
            if safe_sel is None:
                context['state_unreadable'] = True
                return None
            source = safe_sel
        elif not pending.get('applied'):
            return None
        else:
            source = safe_target
    if entry and pending.get('publishing') and not pending.get('applied') and not entry.get('previous'):
        return None
    def matches(path):
        token = file_version(path, out, context)
        if not token:
            return False
        if version is None:
            return True
        ver_str = str(version)
        return ver_str == token if ':' in ver_str else ver_str == token.split(':')[0]
    if matches(source):
        return source
    if version is not None and entry:
        for saved in ('previous', 'next'):
            saved_val = entry.get(saved)
            safe_saved = is_safe_staged_artifact_path(out, revision, saved_val, name) if saved_val is not None else None
            if safe_saved is not None and matches(safe_saved):
                return safe_saved
    return None


def clip_paths(request, context=None):
    out = Path(request['output_dir'])
    context = context or read_context(request)
    return [visible_file(out, f"clips/seg{s['idx'] + 1}.mp4", context) or out / f"clips/seg{s['idx'] + 1}.mp4"
            for s in plan_film(request['film']['shots'], enforce_limit=False)]


def assembly_status(request, context=None):
    out = Path(request['output_dir'])
    context = context or read_context(request)
    paths = clip_paths(request, context)
    versions = [file_version(path, out, context) for path in paths]
    version = hashlib.sha256(json.dumps(versions).encode()).hexdigest()
    ready = bool(paths) and all(versions) and not any(
        rec.get('terminal_failed') or task_unresolved(rec, out_dir=out, clip_path=f'clips/seg{number}.mp4')
        for number in range(1, len(paths) + 1)
        for rec in ((context['state'].get('segs') or {}).get(str(number - 1)) or {},)
        if isinstance(rec, dict)
    )
    asm_path = control.safe_inputs_child(out, 'assembly.json')
    if asm_path is None:
        saved, asm_bad = {}, True
    else:
        saved, asm_bad = _read_json_safe(asm_path, {})
    if asm_bad:
        context['state_unreadable'] = True
    final = out / 'film.mp4'
    if saved:
        pending = saved.get('version') != version or not clip_version(final, out)
    else:
        pending = any(versions) and (not clip_version(final, out) or not all(versions) or any(
            path.stat().st_mtime_ns > final.stat().st_mtime_ns for path in paths if clip_version(path, out)))
    return {'version': version, 'ready': bool(ready), 'pending': bool(pending)}


def record_assembly(request):
    out = Path(request["output_dir"])
    summary = assembly_status(request)
    if summary["ready"] and clip_version(out / "film.mp4", out):
        write_json(out / "inputs" / "assembly.json", {"version": summary["version"]})


def prompt_pair(record, out, number, context):
    """Resolve saved source/H3 locally; a direct H3 override has no paired source."""
    def saved(suffix):
        path = visible_file(out, f'prompts/seg{number}.{suffix}.txt', context)
        return path.read_text(encoding='utf-8') if path else ''
    raw_override = record.get('prompt_override')
    if raw_override is not None and not isinstance(raw_override, dict):
        context['state_unreadable'] = True
        override = {}
    else:
        override = raw_override or {}
    disk_zh = saved('zh') if ('zh' not in record or 'h3' not in record) else ''
    source = (record.get('zh') or '') if 'zh' in record else disk_zh
    if 'h3' in record:
        h3 = record.get('h3') or ''
    else:
        raw_disk_h3 = saved('h3')
        h3 = raw_disk_h3 if (override.get('format') == 'h3' or not source or disk_zh == source) else ''
    if override.get('format') == 'h3':
        return {'source': '', 'h3': h3 or (override.get('text') or ''), 'paired': False}
    paired = bool(source and h3 and record.get('h3_source', source) == source)
    return {'source': source, 'h3': h3, 'paired': paired}


def pending_rewrite_for_segment(context: dict, number: int) -> dict:
    plan_data = context.get('prompt_rewrite') or {}
    if not isinstance(plan_data, dict) or not plan_data or plan_data.get('applied'):
        return {}
    indexed = context.get('_prompt_rewrite_by_number')
    if indexed is None:
        raw_completed = plan_data.get('completed')
        if raw_completed is not None and not isinstance(raw_completed, list):
            context['state_unreadable'] = True
            context['_prompt_rewrite_by_number'] = {}
            return {}
        completed = set()
        for x in (raw_completed or []):
            if not _valid_segment_number(x):
                context['state_unreadable'] = True
                context['_prompt_rewrite_by_number'] = {}
                return {}
            completed.add(int(x))
        raw_targets = plan_data.get('targets')
        if raw_targets is not None and not isinstance(raw_targets, list):
            context['state_unreadable'] = True
            context['_prompt_rewrite_by_number'] = {}
            return {}
        records = context.get('records') or {}
        indexed = {}
        for item in (raw_targets or []):
            if not isinstance(item, dict):
                context['state_unreadable'] = True
                continue
            raw_num = item.get('number')
            if not _valid_segment_number(raw_num):
                context['state_unreadable'] = True
                continue
            num = int(raw_num)
            if num in completed:
                continue
            if _rewrite_target_superseded(records.get(str(num - 1), {}), item, plan_data.get('revision')):
                continue
            indexed[num] = item
        context['_prompt_rewrite_by_number'] = indexed
    target = indexed.get(number)
    if not target:
        return {}
    raw_errors = plan_data.get('errors')
    if raw_errors is not None and not isinstance(raw_errors, dict):
        context['state_unreadable'] = True
        errors = {}
    else:
        errors = raw_errors or {}
    return {
        'revision': plan_data.get('revision'),
        'mode': plan_data.get('mode'),
        'prompt': target.get('prompt'),
        'error': errors.get(str(number)),
    }


def segment_prompt_version(record: dict, version: str | None, pending: dict | None = None, *, reference_version=None, rewrite_pending: dict | None = None) -> str:
    attempt = {key: (pending or {}).get(key) for key in ('revision', 'prompt', 'prompt_format', 'applied')}
    rw_attempt = ({'revision': rewrite_pending.get('revision'), 'prompt': rewrite_pending.get('prompt')}
                  if rewrite_pending and rewrite_pending.get('mode') == 'single' else None)
    payload = [version, record.get('zh'), record.get('h3'), record.get('prompt_override'), record.get('unapplied_edit'), record.get('revision'), attempt, reference_version]
    if rw_attempt is not None:
        payload.append(rw_attempt)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def source_rewrite_required(record, pair, reference_version, *, n_pictures=None):
    if not (pair['paired'] and (not record.get('h3_reference_version') or record['h3_reference_version'] == reference_version)):
        return True
    if n_pictures is not None and pair['h3'] and 'subject_definitions:' in pair['h3'] and film.rewrite.problems(pair['h3'], n_pictures):
        return True
    return False


def segment_needs_h3_rewrite(record, pair, automatic, *, has_clip: bool = False, rewrite_required: bool | None = None) -> bool:
    if not pair['h3']:
        return True
    raw_override = record.get('prompt_override')
    if isinstance(raw_override, dict) and raw_override.get('format') == 'h3':
        return bool(film.rewrite.problems(pair['h3'], len(automatic['pictures'])))
    if not has_clip:
        expected_source = film.segment_prompt_text(record, automatic['source'])
        if pair['source'] != expected_source:
            paired_record = {**record, 'zh': pair['source'], 'h3': pair['h3']}
            if not film.cached_segment_source(paired_record, expected_source, automatic['reference_version'],
                                              len(automatic['pictures']), legacy_source=automatic['legacy_source']):
                return True
    if rewrite_required is not None:
        if rewrite_required:
            return True
        return bool('subject_definitions:' not in pair['h3'] and film.rewrite.problems(pair['h3'], len(automatic['pictures'])))
    if film.rewrite.problems(pair['h3'], len(automatic['pictures'])):
        return True
    return source_rewrite_required(record, pair, automatic['reference_version'], n_pictures=len(automatic['pictures']))


def _pending_source_edit(single_rw: dict, pending: dict, unapplied: dict) -> str:
    if single_rw and isinstance(single_rw.get('prompt'), str) and single_rw['prompt'].strip():
        return single_rw['prompt'].strip()
    if pending and pending.get('prompt_format') == 'source' and isinstance(pending.get('prompt'), str) and pending['prompt'].strip():
        return pending['prompt'].strip()
    if unapplied and unapplied.get('prompt_format') == 'source' and isinstance(unapplied.get('prompt'), str) and unapplied['prompt'].strip():
        return unapplied['prompt'].strip()
    return ''


def automatic_inputs(request, number, context):
    if number not in context['automatic']:
        if 'planned' not in context:
            context['planned'] = plan_film(request['film']['shots'], enforce_limit=False)
        planned = context['planned']
        segment = planned[number - 1]
        raw_frames = context['state'].get('frames')
        if isinstance(raw_frames, dict):
            records = {k: v for k, v in raw_frames.items() if isinstance(v, dict)}
            if len(records) != len(raw_frames):
                context['state_unreadable'] = True
        else:
            records = {}
            if raw_frames is not None:
                context['state_unreadable'] = True
        if 'compositions' not in context and not records:
            context['compositions'] = {}
        if 'compositions' not in context:
            versions = film.frame_reference_versions(request['film'], planned, records)
            context['compositions'] = film.saved_compositions(records, reference_versions=versions)
        pictures = film_refs(request['film'], segment, request['frames'])
        paths = film.picture_paths(Path(request['output_dir']), segment, pictures)
        with use_lang(request.get('lang')):
            source = film.compile_prompt(request['film'], segment, pictures, len(planned), compositions=context['compositions'])

        def legacy_source():
            with use_lang(request.get('lang')):
                return film.compile_prompt(request['film'], segment, pictures, len(planned),
                                           compositions=context['compositions'], scope_wearables=False)

        reference_version = film.reference_version(paths, metadata=context['path_versions'])
        source_version = hashlib.sha256(json.dumps([source, reference_version], ensure_ascii=False).encode()).hexdigest()
        context['automatic'][number] = {'source': source, 'source_version': source_version,
                                        'legacy_source': legacy_source, 'reference_version': reference_version,
                                        'pictures': pictures, 'paths': paths}
    return context['automatic'][number]


def attempt_record(request, context, number):
    pending = context['pending']
    if not _valid_segment_number(number):
        return {}, {}
    pending_num = pending.get('number')
    if not _valid_segment_number(pending_num) or pending_num != number or pending.get('applied'):
        if pending and not pending.get('applied') and not _valid_segment_number(pending_num):
            context['state_unreadable'] = True
        return {}, {}
    active = context['records'].get(str(number - 1), {})
    out = Path(request['output_dir'])
    if 'staged' not in context:
        staged_rec, staged_bad = _read_staged_segment(out, pending, str(number - 1), context)
        context['staged'] = staged_rec
        context['staged_bad'] = staged_bad
    if context.get('staged_bad'):
        return {}, {}
    if not pending.get('publishing') and pending_superseded(active, pending, context['staged'], out=out, number=number):
        return {}, {}
    return pending, context['staged']


def has_local_clip(out, name):
    return out is not None and is_safe_artifact_name(name) and control.has_nonempty_regular_file(out, name)


def task_unresolved(record, *, out_dir=None, clip_path=None):
    return bool(record.get('task') and film._segment_task_unresolved(record, job_dir=out_dir, clip_path=clip_path))


def card_terminal_blocked(card, context):
    live = (context.get('state', {}).get('segs') or {}).get(str(card['number'] - 1))
    return bool((isinstance(live, dict) and live.get('terminal_failed'))
                or (card.get('terminal_failed') and not card.get('url')))


def segment_mutation_locked(out, number, live, pending, staged, *, demo=False):
    if ((live.get('submission_unknown') and not live.get('task'))
            or task_unresolved(live, out_dir=out, clip_path=f'clips/seg{number}.mp4')):
        return True
    if not pending:
        return False
    staged_dir = control.safe_staged_dir(out, pending.get('revision'))
    return bool(staged_dir is None or (staged.get('submission_unknown') and not staged.get('task'))
                or staged_task_unresolved(staged, staged_dir=staged_dir, number=number)
                or (not demo and _staged_clip_uncommitted(staged, staged_dir=staged_dir, number=number))
                or staged_clip_ready(pending, staged, out_dir=out))


def _pending_clip_version_matches(out, pending, number):
    if pending.get('publishing'):
        return True
    target = out / 'clips' / f'seg{number}.mp4'
    try:
        return not control._has_symlink_ancestor(target) and clip_version(target, out) == pending.get('version')
    except OSError:
        return False


def _live_segment_record(state, number):
    records = state.get('segs')
    if records is not None and not isinstance(records, dict):
        raise InputError('segment_changed', number=number)
    live = (records or {}).get(str(number - 1))
    if live is not None and not isinstance(live, dict):
        raise InputError('segment_changed', number=number)
    return live or {}


def edit_retrievable(request, context):
    number = request.get('segment')
    if not _valid_segment_number(number):
        return False
    try:
        active = _live_segment_record(context['state'], number)
    except InputError:
        return False
    pending, staged = attempt_record(request, context, request.get('segment'))
    out = Path(request['output_dir'])
    if not pending or pending.get('revision') != request.get('segment_revision') or not isinstance(pending.get('previous'), dict):
        return False
    if pending.get('publishing') and active.get('revision') == pending['revision']:
        return has_local_clip(out, f'clips/seg{number}.mp4')
    if active.get('submission_unknown') and not active.get('task'):
        return False
    if pending.get('publishing'):
        if pending_superseded(active, pending, staged, out=out, number=number):
            return False
        if staged.get('terminal_failed'):
            return True
    return bool(
        not (staged.get('submission_unknown') and not staged.get('task'))
        and (pending.get('publishing') or not segment_mutation_locked(
            out, pending['number'], context['records'].get(str(pending['number'] - 1), {}), {}, {},
        ))
        and _pending_clip_version_matches(out, pending, pending['number'])
        and (staged_task_unresolved(staged, staged_dir=control.safe_staged_dir(out, pending.get('revision')), number=pending['number'])
             or staged_clip_ready(pending, staged, out_dir=out)
             or staged_download_available(out, pending, staged, number))
    )


def view(request, artifacts, editable, *, context=None, editable_numbers=None):
    out = Path(request['output_dir'])
    context = context or read_context(request)
    if 'planned' not in context:
        context['planned'] = plan_film(request['film']['shots'], enforce_limit=False)
    planned = context['planned']
    urls = {a['path']: a['url'] for a in artifacts if a['kind'] == 'video'}
    cards = []
    for segment in planned:
        number = segment['idx'] + 1
        record = context['records'].get(str(number - 1), {})
        path = visible_file(out, f'clips/seg{number}.mp4', context)
        version = file_version(path, out, context) if path else None
        pair = prompt_pair(record, out, number, context)
        pending, staged = attempt_record(request, context, number)
        raw_pending = context['pending']
        if raw_pending.get('number') == number and pending_edit_locked(request, context):
            pending, staged = raw_pending, context.get('staged') or {}
        rw_pending = pending_rewrite_for_segment(context, number)
        raw_unapplied = record.get('unapplied_edit')
        if raw_unapplied is not None and not isinstance(raw_unapplied, dict):
            context['state_unreadable'] = True
            unapplied = {}
        else:
            unapplied = _visible_unapplied_edit(record) if not pending else {}
        attempted = staged if pending else record
        unknown = bool((record.get('submission_unknown') and not record.get('task'))
                       or (staged.get('submission_unknown') and not staged.get('task')))
        staged_dir = control.safe_staged_dir(out, pending.get('revision')) if pending else None
        staged_task_pending = bool(pending and staged_task_unresolved(
            staged, staged_dir=staged_dir, number=number,
        ))
        task_pending = staged_task_pending or task_unresolved(
            record, out_dir=out, clip_path=f'clips/seg{number}.mp4',
        )
        publishing = bool(pending and (staged_clip_ready(pending, staged, out_dir=out)
                                       or _staged_publication_pending(pending, staged)
                                       or (not staged_task_pending and _staged_clip_uncommitted(
                                           staged, staged_dir=staged_dir, number=number, demo=request.get("demo")))))
        live_pending = bool(pending and (publishing or task_pending or unknown))
        rw_active = bool(rw_pending and not live_pending)
        error = (rw_pending.get('error') if rw_active else None) or pending.get('error') or rw_pending.get('error') or attempted.get('error') or unapplied.get('error')
        terminal = bool(attempted.get('terminal_failed'))
        unsubmitted_pending = bool((pending and not pending.get('applied') and not attempted.get('task') and not unknown) or unapplied or rw_pending)
        automatic = automatic_inputs(request, number, context)
        single_rw = rw_pending if (rw_active and rw_pending.get('mode') == 'single') else {}
        fmt = ('source' if single_rw else None) or pending.get('prompt_format') or unapplied.get('prompt_format') or ('source' if (pair['source'] or not pair['h3']) else 'h3')
        raw_override = record.get('prompt_override')
        if raw_override is not None and not isinstance(raw_override, dict):
            context['state_unreadable'] = True
            override = {}
        else:
            override = raw_override or {}
        default_prompt = (pair['source'] or automatic['source']) if fmt == 'source' else pair['h3']
        prompt = single_rw.get('prompt') if single_rw.get('prompt') is not None else (pending.get('prompt') if pending else (unapplied.get('prompt') if unapplied.get('prompt') is not None else default_prompt))
        recoverable = bool(prompt or pair['h3'] or automatic['source'])
        card_editable = editable if editable_numbers is None else (editable and number in editable_numbers)
        can_edit_card = bool(card_editable and not task_pending and not unknown and not publishing)
        can_generate = bool(can_edit_card and recoverable)
        references = []
        for i, (picture, source) in enumerate(zip(automatic['pictures'], automatic['paths']), 1):
            reference = {'number': i, 'kind': picture['kind'], 'available': source.is_file()}
            if picture['kind'] == 'cast':
                reference['name'] = picture['cast']['name']
            if picture['kind'] == 'frame':
                reference['shot'] = request['film']['shots'].index(segment['shots'][picture['shot']]) + 1
            references.append(reference)
        pending_src_draft = _pending_source_edit(single_rw, pending, unapplied)
        src_rewrite_req = source_rewrite_required(record, pair, automatic['reference_version'], n_pictures=len(automatic['pictures']))
        clip_prompts = record.get('clip_prompts') if (version and isinstance(record.get('clip_prompts'), dict)) else None
        attempted_url = str(attempted.get('comfyui_url') or '').strip()
        node_label = comfy.endpoint_label(attempted_url) if attempted_url else None
        cards.append({'number': number, 'start': segment['start'], 'end': segment['end'], 'seconds': segment['seconds'],
                      'shots': len(segment['shots']), 'url': urls.get(str(out / f'clips/seg{number}.mp4')) if version else None,
                      'version': version, 'can_regenerate': can_generate, 'can_rewrite': can_edit_card, 'editable': can_edit_card,
                      'chained_next': request['frames'] != 'shot' and number < len(planned),
                      'prompt': prompt or '', 'prompt_format': fmt,
                      'prompt_version': segment_prompt_version({**record, 'zh': pair['source'], 'h3': pair['h3']}, version, pending, reference_version=automatic['reference_version'], rewrite_pending=rw_pending),
                      'source_prompt': pair['source'], 'h3_prompt': pair['h3'],
                      'prompts_unapplied_to_clip': bool(version and record.get('manual_rewrite')),
                      'clip_source_prompt': clip_prompts.get('zh', '') if clip_prompts is not None else None,
                      'clip_h3_prompt': clip_prompts.get('h3', '') if clip_prompts is not None else None,
                      'source_rewrite_required': src_rewrite_req,
                      'h3_missing': bool((pending_src_draft and pending_src_draft != pair['source']) or segment_needs_h3_rewrite(record, pair, automatic, has_clip=bool(version), rewrite_required=src_rewrite_req)),
                      'automatic_source_prompt': automatic['source'], 'source_changed': bool(override.get('source_version') and override['source_version'] != automatic['source_version']),
                      'error': error, 'attempt_error': pending.get('attempt_error') or unapplied.get('attempt_error'), 'task_pending': task_pending,
                      'live_progress': attempted.get('live_progress') if (task_pending and isinstance(attempted.get('live_progress'), dict)) else None,
                      'cny': _finite_metric(record.get('cny')), 'run_s': _finite_metric(record.get('run_s')), 'wall_s': _finite_metric(record.get('wall_s')),
                      'provider': record.get('provider') or attempted.get('provider'),
                      'node_label': node_label or None,
                      'submission_unknown': unknown, 'terminal_failed': terminal, 'attempt_revision': single_rw.get('revision') or pending.get('revision') or unapplied.get('revision') or record.get('revision'),
                      'applied_revision': record.get('revision'), 'publishing': publishing, 'reference_images': references,
                      'reference_history_known': 'reference_images' in record, 'references_for_regeneration': True,
                      'board_omitted': bool(request['film'].get('board') and not any(p['kind'] == 'board' for p in automatic['pictures'])),
                      'omitted_frames': max(0, len(segment['shots']) - sum(p['kind'] == 'frame' for p in automatic['pictures'])) if request['frames'] == 'shot' else 0})
    return cards


def selected_segment(request, number):
    planned = plan_film(request["film"]["shots"], enforce_limit=not _is_drain_only(request))
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(planned):
        raise InputError("segment_number", number=number, count=len(planned))
    return planned[number - 1]


def preflight(request, env):
    if request['operation'] in ('rewrite_segment', 'rewrite_prompts'):
        require_committed_publication(request)
        if request['operation'] == 'rewrite_segment':
            targets = [selected_segment(request, request.get('segment'))]
        else:
            scope = request.get('rewrite_scope', 'missing')
            if scope not in ('missing', 'all'):
                raise InputError('segment_value', field='scope', value=json.dumps(scope, ensure_ascii=False)[:100],
                                 expected=message('segment_expected_scope', request['lang']))
            targets = plan_film(request['film']['shots'])
        out = Path(request['output_dir'])
        context = read_context(request)
        _require_readable_context(request, context, number=request.get('segment') if request['operation'] == 'rewrite_segment' else None)
        _ensure_no_locked_segments(request, context, target_number=request.get('segment') if request['operation'] == 'rewrite_segment' else None)
        for seg in targets:
            number = seg['idx'] + 1
            pending_seg, staged_seg = attempt_record(request, context, number)
            _require_readable_context(request, context, number=number)
            live = context['records'].get(str(seg['idx']), {})
            if segment_mutation_locked(out, number, live, pending_seg, staged_seg, demo=request.get("demo")):
                raise InputError('segment_locked', number=number)
        if request['demo']:
            return
        for seg in targets:
            pics = film_refs(request['film'], seg, request['frames'])
            for pic, path in zip(pics, film.picture_paths(out, seg, pics)):
                if pic['kind'] != 'prev' and not path.is_file():
                    raise InputError('missing_image', path=str(path))
        names = config.llm_settings(env)['key_names']
        if not any(env.get(name, '').strip() for name in names):
            raise InputError('keys', names=' / '.join(names))
        return
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise InputError('segment_ffmpeg')
    if request['operation'] == 'assemble':
        require_committed_publication(request)
        return
    segment = selected_segment(request, request.get('segment'))
    out = Path(request['output_dir'])
    if '_segment_preparation' in request:
        pending = request['_segment_preparation'] or {}
    else:
        seg_edit_path = control.safe_inputs_child(out, 'segment-edit.json')
        if seg_edit_path is None:
            raise InputError('segment_changed', number=request['segment'])
        pending, pend_bad = _read_json_safe(seg_edit_path, {})
        if (pend_bad or not pending or pending.get('revision') != request.get('segment_revision')
                or not _valid_segment_number(pending.get('number')) or pending['number'] != request.get('segment')):
            raise InputError('segment_changed', number=request['segment'])
    if pending.get('applied'):
        return
    if not isinstance(pending.get('previous'), dict):
        raise InputError('segment_changed', number=request['segment'])
    if '_segment_preparation' not in request and not pending.get('publishing') and not _pending_clip_version_matches(out, pending, request['segment']):
        raise InputError('segment_changed', number=request['segment'])
    staged, staged_bad = _read_staged_segment(out, pending, str(segment['idx']))
    if staged_bad:
        raise InputError('segment_changed', number=request['segment'])
    state_path = control.safe_output_child(out, 'state.json')
    if state_path is None:
        raise InputError('segment_changed', number=request['segment'])
    raw_state, raw_state_bad = _read_json_safe(state_path, {})
    if raw_state_bad:
        raise InputError('segment_changed', number=request['segment'])
    number = request['segment']
    active_rec = _live_segment_record(raw_state, number)
    if pending.get('publishing') and active_rec.get('revision') == pending['revision']:
        if has_local_clip(out, f'clips/seg{number}.mp4'):
            return
        raise InputError('segment_media', path=f'clips/seg{number}.mp4')
    if pending.get('publishing') and active_rec.get('submission_unknown') and not active_rec.get('task'):
        raise InputError('segment_changed', number=number)
    if not pending.get('publishing') and segment_mutation_locked(out, number, active_rec, {}, {}):
        raise InputError('segment_locked', number=number)
    if '_segment_preparation' not in request and pending_superseded(active_rec, pending, staged, out=out, number=number):
        raise InputError('segment_changed', number=request['segment'])
    if (request['demo'] or staged_download_available(out, pending, staged, number)
            or (pending.get('publishing') and staged.get('terminal_failed'))):
        return
    if (pending.get('generated') or pending.get('publishing')) and not staged.get('task'):
        raise InputError('segment_media', path=f'clips/seg{number}.mp4')
    if staged.get('terminal_failed'):
        raise InputError('segment_terminal', number=request['segment'])
    if staged.get('submission_unknown') and not staged.get('task'):
        raise InputError('segment_locked', number=request['segment'])
    from .inputs import invalid, resumable_comfyui_state, video_provider_missing_keys
    drain_only = bool(request.get('drain_only'))
    if staged.get('task'):
        seg_provider = staged.get('provider') or 'runninghub'
    else:
        if drain_only:
            return
        try:
            seg_provider = config.video_settings(env)['provider']
        except ValueError:
            invalid('COMFYUI_URL', '[URL]', 'choice')
    check_env = env
    if seg_provider == 'comfyui' and staged.get('task'):
        saved_urls, needs_pool = resumable_comfyui_state(request, env)
        if saved_urls and not needs_pool:
            check_env = (
                config.drain_video_env(env, comfyui_urls=saved_urls)
                if drain_only
                else {**env, 'COMFYUI_URL': config.format_endpoint_urls(saved_urls)}
            )
        elif drain_only:
            check_env = config.drain_video_env(env)
            primary = config.video_settings(check_env)["comfyui_urls"][:1]
            check_env = config.drain_video_env(check_env, comfyui_urls=primary)
    missing_video = video_provider_missing_keys(seg_provider, check_env)
    if missing_video:
        raise InputError('keys', names=', '.join(missing_video))
    if staged.get('task'):
        return
    if pending.get('prompt_format') == 'source' and not pending.get('reuse_h3') and not staged.get('h3'):
        names = config.llm_settings(env)['key_names']
        if not any(env.get(name, '').strip() for name in names):
            raise InputError('keys', names=' / '.join(names))
    pics = film_refs(request['film'], segment, request['frames'])
    for path in film.picture_paths(out, segment, pics):
        if not path.is_file():
            raise InputError('missing_image', path=str(path))


def regeneration_plan(request, number, version, *, prompt=None, prompt_format=None, prompt_version=None):
    selected_segment(request, number)
    out = Path(request['output_dir'])
    context = read_context(request)
    _ensure_no_locked_segments(request, context, target_number=number)
    previous = context['records'].get(str(number - 1), {})
    _require_unlocked_pending_edit(request, context)
    pending, staged = attempt_record(request, context, number)
    _require_readable_context(request, context, number=number)
    if segment_mutation_locked(out, number, previous, pending, staged, demo=request.get("demo")):
        raise InputError('segment_locked', number=number)
    path = visible_file(out, f'clips/seg{number}.mp4', context)
    current = clip_version(path, out) if path else None
    pair = prompt_pair(previous, out, number, context)
    # Persist the actual pair even when it was recovered from legacy prompt files.
    previous = {**previous, 'zh': pair['source'], 'h3': pair['h3']}
    if current != version:
        raise InputError('segment_changed', number=number)
    automatic = automatic_inputs(request, number, context)
    rw_pending = pending_rewrite_for_segment(context, number)
    edited = any(value is not None for value in (prompt, prompt_format, prompt_version))
    if edited:
        for field, value, valid in (
                ('prompt', prompt, isinstance(prompt, str) and bool(prompt.strip())),
                ('prompt_format', prompt_format, prompt_format in ('source', 'h3')),
                ('prompt_version', prompt_version, isinstance(prompt_version, str) and bool(prompt_version))):
            if not valid:
                raise InputError('segment_value', field=field, value=json.dumps(value, ensure_ascii=False)[:100], expected=message("segment_expected_" + field, request["lang"]))
        if prompt_version != segment_prompt_version(previous, current, pending, reference_version=automatic['reference_version'], rewrite_pending=rw_pending):
            raise InputError('segment_prompt_changed', field='prompt_version', number=number)
    else:
        if pending or (not current and not pair['h3']) or (not request['demo'] and not pair['h3']):
            raise InputError('segment_prompt', number=number)
        prompt_format = 'source' if pair['source'] else 'h3'
        prompt = pair['source'] if pair['source'] else pair['h3']
    if prompt_format == 'h3' and edited:
        issues = film.rewrite.problems(prompt, len(automatic['pictures']))
        if issues:
            raise InputError('segment_h3_invalid', field='prompt', detail='; '.join(issues)[:250])
        prompt = film.rewrite.strip_h3_wrappers(prompt)
    if edited and isinstance(prompt, str):
        _validate_single_segment_prompt_size(prompt, field='prompt')
    if isinstance(prompt, str):
        _validate_projected_state_json_size(out, _projected_segment_state_delta(prompt, previous), field='prompt')
    clean_previous = {k: v for k, v in previous.items() if k not in ('unapplied_edit', 'attempt_blocked')}
    n_pics = len(automatic['pictures'])
    preserve_paired_source = bool(
        previous.get('manual_rewrite')
        and prompt_format == 'h3'
        and pair['paired']
        and pair['source']
        and prompt == pair['h3']
        and not source_rewrite_required(clean_previous, pair, automatic['reference_version'], n_pictures=n_pics)
        and not film.rewrite.problems(pair['h3'], n_pics)
    )
    reuse = bool(
        preserve_paired_source
        or (prompt_format == 'source' and clean_previous.get('h3')
            and (not edited or (prompt == pair['source']
            and not source_rewrite_required(clean_previous, pair, automatic['reference_version'], n_pictures=n_pics))))
    )
    return {'number': number, 'revision': uuid.uuid4().hex, 'version': version, 'prompt_version': prompt_version,
            'prompt': prompt, 'prompt_format': prompt_format, 'previous': clean_previous, 'applied': False,
            'source_version': automatic['source_version'], 'reference_version': automatic['reference_version'],
            'automatic_source': automatic['source'],
            'reuse_h3': reuse, 'preserve_paired_source': preserve_paired_source, 'explicit_prompt': edited}


def prepare_regeneration(request, number, version, *, prompt=None, prompt_format=None, prompt_version=None):
    out = Path(request['output_dir'])
    film._recover_redo_backups(out, out / 'state.json')
    preparation = regeneration_plan(request, number, version, prompt=prompt, prompt_format=prompt_format, prompt_version=prompt_version)
    existing = read_json(out / 'inputs' / 'segment-edit.json', {})
    pending = existing if not existing.get('applied') else {}
    if pending and pending.get('number') != number:
        reconcile_pending_segment(out, keep_pending=False, supersede=False, defer_unlink=True, demo=request.get('demo'))
    else:
        index = str(number - 1)
        job = film.Job(out)
        live = job.state['segs'].get(index)
        staged, staged_bad = _read_staged_segment(out, pending, index)
        if not staged_bad and staged.get('terminal_failed'):
            live = job.state['segs'].setdefault(index, {})
            if _mark_failed_staged_billing(live, pending, staged, out=out):
                for field in ('cny', 'coins', 'run_s', 'billing_complete', 'prior_cny', 'prior_coins',
                              'prior_run_s', 'prior_billing_complete', 'billed_task', 'billed_edit_revision',
                              'unconfirmed_billing', 'file'):
                    if field in live:
                        preparation['previous'][field] = copy.deepcopy(live[field])
                    else:
                        preparation['previous'].pop(field, None)
                _validate_rewrite_json_size(preparation, field='prompt')
                live.pop('attempt_blocked', None)
                job.save(durable=True)
        elif live is not None and preparation['previous'] != live:
            live.pop('unapplied_edit', None)
            live.pop('attempt_blocked', None)
            job.save()
    reconcile_pending_prompt_rewrite(out, request, clear_number=number, archive_single_except=number, clear_all=True)
    if not (out / 'inputs' / 'assembly.json').exists() and not assembly_status(request)['pending']:
        record_assembly(request)
    staged_dir = control.safe_staged_dir(out, preparation['revision'])
    if staged_dir is None:
        raise OSError("Unsafe staged segment directory")
    if staged_dir.exists():
        raise FileExistsError(f"Staged segment directory already exists: {staged_dir}")
    control.safe_mkdir_child(out / 'inputs', staged_dir.name)
    try:
        write_json(staged_dir / 'state.json', {'frames': {}, 'segs': {}})
        control.fsync_directory(staged_dir)
        control.fsync_directory(out / 'inputs')
        write_json(out / 'inputs' / 'segment-edit.json', preparation)
    except BaseException:
        try:
            control.safe_unlink_child(staged_dir, 'state.json')
            with control._safe_child_location(out / 'inputs', staged_dir.name) as (child, dfd):
                os.rmdir(child, dir_fd=dfd)
        except OSError:
            pass
        raise
    return preparation['revision']


def prepare_prompt(staged, request, pending, segment):
    number, index = pending['number'], str(segment['idx'])
    prompt_format = pending.get('prompt_format')
    previous = pending['previous']
    legacy = pending.get('explicit_prompt') is False
    rec = staged.state['segs'].get(index, {})
    if not rec:
        if not prompt_format or legacy:  # Existing version-only requests reuse their saved H3.

            rec = {key: previous[key] for key in ('zh', 'h3', 'pics', 'prompt_override', 'h3_source', 'h3_reference_version') if key in previous}
        elif prompt_format == 'h3' and pending.get('preserve_paired_source'):
            rec = {'zh': previous['zh'], 'h3': pending['prompt'], 'h3_source': previous['zh']}
            if 'prompt_override' in previous:
                rec['prompt_override'] = previous['prompt_override']
        elif prompt_format == 'h3':
            rec = {'zh': '', 'h3': pending['prompt'], 'h3_source': None}
        else:
            rec = {'zh': pending['prompt']}
            if pending.get('reuse_h3'):
                rec.update(h3=previous['h3'], h3_source=pending['prompt'])
        staged.put('segs', index, **rec)
    drain_only = _is_drain_only(request)
    if prompt_format == 'source' and not rec.get('h3') and not legacy and not rec.get('task'):
        if drain_only:
            raise control.JobPaused(control_path=control.control_file(Path(request['output_dir'])))
        pictures = film_refs(request['film'], segment, request['frames'])
        if request['demo']:
            h3 = ''
        else:
            staged.log('segment rewrite', pending['revision'], 'format', prompt_format, 'cache miss')
            pause_check = control.make_pause_checker(Path(request['output_dir']))
            with control.admission_scope(pause_check):
                h3 = film.rewrite.rewrite(pending['prompt'], len(pictures), segment['seconds'], request['film']['aspect'])
        staged.put('segs', index, h3=h3, h3_source=pending['prompt'])
    if prompt_format and not legacy:
        if pending.get('preserve_paired_source'):
            if previous.get('prompt_override'):
                staged.put('segs', index, prompt_override=previous['prompt_override'])
        else:
            baseline_zh = previous.get('zh') or pending.get('automatic_source', '')
            if prompt_format == 'h3' or pending['prompt'] != baseline_zh or previous.get('prompt_override'):
                staged.put('segs', index, prompt_override={'format': prompt_format, 'text': pending['prompt'], 'source_version': pending['source_version']})
        pics_list = film_refs(request['film'], segment, request['frames'])
        pic_paths = film.picture_paths(Path(request['output_dir']), segment, pics_list)
        h3_ref_ver = pending['reference_version'] if all(p.is_file() for p in pic_paths) else None
        staged.put('segs', index, h3_reference_version=h3_ref_ver,
                   pics=[p['kind'] for p in pics_list])
    current = staged.state['segs'][index]
    for suffix, key in (('zh', 'zh'), ('h3', 'h3')):
        _write_text_atomic(staged.dir / 'prompts' / f'seg{number}.{suffix}.txt', current.get(key) or '')
    staged.log('segment prompt', pending['revision'], 'format', prompt_format or 'legacy', 'cache', bool(rec.get('h3')))


def publish_file(source, target):
    control.atomic_copy_regular_file(source.parent, source.name, target)


def _finish_segment_publication(out, pending_path, pending, target, lang):
    number = pending['number']
    reconcile_pending_prompt_rewrite(out, clear_number=number)
    pending.update(applied=True, publishing=False, active={"revision": pending["revision"], "file": str(target)})
    write_json(pending_path, pending)
    control.fsync_directory(pending_path.parent)
    print(message("segment_done", lang, number=number), flush=True)


def _rollback_segment_publication(out, pending_path, pending):
    backups = []
    files = pending.get('files')
    number = pending['number']
    allowed = {f'clips/seg{number}.mp4', f'clips/seg{number}-last.jpg',
               f'prompts/seg{number}.zh.txt', f'prompts/seg{number}.h3.txt'}
    if not isinstance(files, dict) or not files or files.keys() - allowed:
        raise InputError('segment_changed', number=pending['number'])
    for name, entry in files.items():
        target = is_safe_output_artifact_path(out, name)
        if target is None or not isinstance(entry, dict) or 'previous' not in entry:
            raise InputError('segment_changed', number=pending['number'])
        previous = entry['previous']
        backup = None
        if previous is not None:
            backup = is_safe_staged_artifact_path(out, pending['revision'], previous, name)
            if backup is None or backup.name != f'previous-{target.name}' or not control.safe_child_exists(backup.parent, backup.name):
                raise InputError('segment_changed', number=pending['number'])
        backups.append((target, backup))
    for target, backup in backups:
        if backup is None:
            control.safe_unlink_child(target.parent, target.name)
        else:
            publish_file(backup, target)
    for directory in {target.parent for target, _ in backups}:
        control.fsync_directory(directory)
    pending.update(publishing=False, generated=False)
    pending.pop('files')
    write_json(pending_path, pending)
    control.fsync_directory(pending_path.parent)


def _regenerate(request):
    out = Path(request["output_dir"])
    film._recover_redo_backups(out, out / "state.json")
    pending_path = out / "inputs" / "segment-edit.json"
    pending = read_json(pending_path, {})
    if (not pending or pending.get("revision") != request.get("segment_revision")
            or (request.get("segment") is not None and pending.get("number") != request.get("segment"))):
        raise InputError("segment_changed", number=request.get("segment"))
    segment = selected_segment(request, pending.get("number"))
    if pending.get("applied"):
        return
    number, index = pending["number"], str(segment["idx"])
    if not isinstance(pending.get("previous"), dict):
        raise InputError("segment_changed", number=number)
    target = out / "clips" / f"seg{number}.mp4"
    tail = target.with_name(f"seg{number}-last.jpg")
    if not pending.get("publishing") and clip_version(target, out) != pending.get("version"):
        raise InputError("segment_changed", number=number)
    staged_dir = control.safe_staged_dir(out, pending.get("revision"))
    if staged_dir is None or control.safe_staged_state_path(out, pending.get("revision")) is None:
        raise InputError("segment_changed", number=number)
    staged = film.Job(staged_dir)
    active_state_path = control.safe_output_child(out, "state.json")
    if active_state_path is None:
        raise InputError("segment_changed", number=number)
    raw_active_state, active_state_bad = _read_json_safe(active_state_path, {})
    if active_state_bad:
        raise InputError("segment_changed", number=number)
    active_rec = _live_segment_record(raw_active_state, number)
    if pending.get('publishing') and active_rec.get('revision') == pending['revision']:
        if not control.require_nonempty_regular_file(out, f'clips/{target.name}'):
            raise InputError("segment_media", path=str(target))
        if not control.require_nonempty_regular_file(out, f'clips/{tail.name}'):
            duration = media.duration(target) if request.get("demo") else _probe_video_duration(target)
            if duration <= 0:
                raise InputError("segment_media", path=str(target))
            media.last_frame(target, tail)
        _retire_publication_backups(request, out, index, target)
        _finish_segment_publication(out, pending_path, pending, target, request['lang'])
        return
    if pending.get('publishing') and active_rec.get('submission_unknown') and not active_rec.get('task'):
        raise InputError('segment_changed', number=number)
    if not pending.get("publishing") and segment_mutation_locked(out, number, active_rec, {}, {}):
        raise InputError("segment_locked", number=number)
    if pending_superseded(active_rec, pending, staged.state["segs"].get(index, {}), out=out, number=number):
        raise InputError("segment_changed", number=number)
    control.safe_mkdir_child(out, "clips")
    control.safe_mkdir_child(staged.dir, "clips")
    candidate = staged.dir / "clips" / target.name
    candidate_tail = candidate.with_name(tail.name)
    staged_rec = staged.state["segs"].get(index, {})
    if pending.get('publishing') and staged_rec.get('terminal_failed'):
        raise InputError("segment_media", path=str(candidate))
    if staged_rec.get("task") and not staged_rec.get("terminal_failed") and not pending.get("publishing"):
        # Discard only invalid staging links so the accepted task can recreate its media.
        for path in (candidate, candidate_tail):
            control.safe_unlink_child(path.parent, path.name, symlink_only=True)
    for path in (candidate, candidate_tail, target, tail):
        control.safe_child_exists(path.parent, path.name)
    duration = None
    publishing_ready = pending.get("publishing") and staged_clip_ready(pending, staged_rec, out_dir=out)
    if publishing_ready and not request.get("demo"):
        duration = _probe_video_duration(candidate)
        publishing_ready = duration > 0
    if not publishing_ready:
        already_generated = pending.get("generated")
        downloaded = staged_download_available(out, pending, staged_rec, number)
        can_repoll = bool(staged_rec.get("task") and not request.get("demo"))
        retry_download = False
        if downloaded:
            if not has_local_clip(staged.dir, f"clips/{candidate_tail.name}"):
                try:
                    film._finish_segment_tail(staged, number - 1, candidate, candidate_tail)
                except control.JobPaused:
                    raise
                except (RuntimeError, subprocess.CalledProcessError) as exc:
                    if not can_repoll or not film.is_corrupt_media_tail_error(exc):
                        raise
                    retry_download = True
                already_generated = False
            if not retry_download and not request.get("demo"):
                if duration is None:
                    duration = _probe_video_duration(candidate)
                retry_download = duration <= 0
                if retry_download and not can_repoll:
                    raise InputError("segment_media", path=str(candidate))
            if retry_download:
                staged.put("segs", index, phase="tail")
                control.safe_unlink_child(candidate_tail.parent, candidate_tail.name)
        if not downloaded or retry_download:
            has_accepted_task = bool(staged_rec.get("task"))
            if (already_generated or pending.get("publishing")) and not has_accepted_task:
                raise InputError("segment_media", path=str(candidate))
            if not has_accepted_task:
                if not request.get("demo") and _staged_clip_uncommitted(staged_rec, staged_dir=staged.dir, number=number):
                    raise InputError("segment_locked", number=number)
                if _is_drain_only(request):
                    raise control.JobPaused(control_path=control.control_file(out))
                control.check_pause(out)
            if not pending.get("publishing"):
                pending.pop("generated", None)
            pending.update(phase="rewrite", error=None)
            write_json(pending_path, pending)
            prepare_prompt(staged, request, pending, segment)
            if not staged.state["segs"].get(index, {}).get("task"):
                if _is_drain_only(request):
                    raise control.JobPaused(control_path=control.control_file(out))
                control.check_pause(out)
            pending["phase"] = "generation"
            write_json(pending_path, pending)
            if request["demo"]:
                from .demo import render_clip
                render_clip(candidate, segment["seconds"], request["film"]["aspect"], f"seg{number} / {pending['revision'][:6]}")
                media.last_frame(candidate, candidate_tail)
                staged.put("segs", index, file=str(candidate), cny=0, run_s=0)
            else:
                pics = film_refs(request["film"], segment, request["frames"])
                paths = film.picture_paths(out, segment, pics)
                if not staged.state['segs'][index].get('task'):
                    staged.put('segs', index, reference_images=[{'number': n, 'kind': picture['kind'], 'name': picture.get('cast', {}).get('name')} for n, picture in enumerate(pics, 1)])
                retry_options = {"retry_download": True} if retry_download else {}
                film.gen_segment(staged, request["film"], segment, pics, reference_paths=paths, control_dir=out, **retry_options)
                if has_local_clip(staged.dir, f"clips/{candidate.name}") and not has_local_clip(staged.dir, f"clips/{candidate_tail.name}"):
                    media.last_frame(candidate, candidate_tail)
                if not _is_drain_only(request):
                    pause_check = control.make_pause_checker(out)
                    check_kw = {"should_pause": pause_check} if pause_check is not None else {}
                    film.stage_check(staged, request["film"], [segment], **check_kw)
            already_generated = False
            duration = None
        if not already_generated:
            if (not film.segment_download_complete(staged.dir, number - 1, staged.state["segs"].get(index))
                    or not has_local_clip(staged.dir, f"clips/{candidate_tail.name}")):
                raise InputError("segment_media", path=str(candidate))
            if duration is None:
                duration = media.duration(candidate) if request.get("demo") else _probe_video_duration(candidate)
            if duration <= 0:
                raise InputError("segment_media", path=str(candidate))
            fd, _ = control.open_safe_regular_file(staged.dir, candidate.relative_to(staged.dir))
            try:
                if os.name != "nt":
                    control._fsync_fd(fd)
            finally:
                os.close(fd)
            control.fsync_directory(candidate.parent)
            staged.save(durable=True)
            pending.update(generated=True, phase="publish")
            write_json(pending_path, pending)
    if (not film.segment_download_complete(staged.dir, number - 1, staged.state["segs"].get(index))
            or not has_local_clip(staged.dir, f"clips/{candidate_tail.name}")):
        raise InputError("segment_media", path=str(candidate))
    group = [(candidate, target), (candidate_tail, tail)]
    for suffix in ('zh', 'h3'):
        prompt = staged.dir / 'prompts' / f'seg{number}.{suffix}.txt'
        if control.safe_child_exists(prompt.parent, prompt.name):
            group.append((prompt, out / 'prompts' / prompt.name))
    if len(group) > 2:
        control.safe_mkdir_child(out, 'prompts')
    previous = dict(pending["previous"])
    if not request.get("demo") and _invalid_segment_metrics(previous):
        previous["billing_complete"] = False
    if not request.get("demo") and pending.get("version") and not previous.get("file"):
        previous["file"] = str(target)
    film.collapse_prior_billing(previous, segment=True)
    if not pending.get('publishing'):
        files = {}
        for source, path in group:
            backup = staged.dir / f'previous-{path.name}'
            has_previous = control.safe_child_exists(path.parent, path.name)
            if has_previous:
                publish_file(path, backup)
            files[path.relative_to(out).as_posix()] = {'previous': str(backup) if has_previous else None, 'next': str(source)}
        write_json(staged.dir / 'previous.json', previous)
        pending.update(publishing=True, files=files)
        write_json(pending_path, pending)
        control.fsync_directory(staged.dir)
        control.fsync_directory(pending_path.parent)
    for source, path in group:
        publish_file(source, path)
    active = film.Job(out)
    staged_rec = staged.state["segs"][index]
    incoming = {**staged_rec, "file": str(candidate)}
    if not request.get("demo") and _invalid_segment_metrics(incoming):
        incoming["billing_complete"] = False
    film.collapse_prior_billing(incoming, segment=True)
    billing = _publication_billing(previous, incoming)
    if request.get("demo"):
        billing["billing_complete"] = True
    published = {**staged_rec, **billing, "file": str(target), "revision": pending["revision"], "error": None}
    if frames.finite_nonnegative_number(staged_rec.get("cny")) is None and "billed_task" in published:
        published["billed_task"] = None
    pending_billing = published.get("unconfirmed_billing")
    if isinstance(pending_billing, dict):
        raw_prior = pending_billing.get("prior")
        prior = dict(raw_prior) if isinstance(raw_prior, dict) else {}
        if raw_prior is None:
            prior = {field: staged_rec[f"prior_{field}"] for field in ("cny", "coins", "run_s", "billing_complete")
                     if f"prior_{field}" in staged_rec}
        elif not isinstance(raw_prior, dict):
            prior["billing_complete"] = False
        if not request.get("demo") and (
            _invalid_segment_metrics(prior) or _invalid_segment_metrics(staged_rec)
            or staged_rec.get("prior_billing_complete") is False
            or any(billing[field] is None
                   and all(frames.finite_nonnegative_number(record.get(field)) is not None
                           for record in (previous, incoming))
                   for field in ("coins", "run_s"))
        ):
            prior["billing_complete"] = False
        prior_totals = _publication_billing(previous, prior)
        published["unconfirmed_billing"] = {
            **pending_billing,
            "prior_complete": pending_billing.get("prior_complete") is True and prior_totals["billing_complete"],
            **({"prior": {f: prior_totals.get(f) for f in ("cny", "coins", "run_s")}} if isinstance(raw_prior, dict) else {}),
        }
    film.clear_prior_billing(published)
    published.pop("phase", None)
    published.pop("error_code", None)
    active.state["segs"][index] = published
    active.save(durable=True)
    _retire_publication_backups(request, out, index, target, duration=duration)
    _finish_segment_publication(out, pending_path, pending, target, request["lang"])


def _publication_billing(previous, incoming):
    totals = film.accumulate_billing(previous, incoming, segment=True)
    if any(totals[field] is None and all(frames.finite_nonnegative_number(record.get(field)) is not None
                                        for record in (previous, incoming))
           for field in ("coins", "run_s")):
        totals["billing_complete"] = False
    return totals


def _retire_publication_backups(request, out, index, target, *, duration=None):
    try:
        film._recover_segment_submit_backups(out, index)
    except OSError as exc:
        with use_lang(request["lang"]):
            print(film.message("film_assembly_cleanup_failed", path=target, detail=exc), file=sys.stderr)
    film._retire_submit_backups(target, key=index, duration=duration)


def regenerate(request):
    try:
        _regenerate(request)
    except control.JobPaused:
        raise
    except (Exception, SystemExit):
        out = Path(request['output_dir'])
        path = out / 'inputs' / 'segment-edit.json'
        pending, pending_bad = _read_json_safe(path, {})
        if (not pending_bad and pending.get('revision') == request.get('segment_revision')
                and not pending.get('applied') and _valid_segment_number(pending.get('number'))):
            staged, staged_bad = _read_staged_segment(out, pending, str(pending['number'] - 1))
            if pending.get('publishing') and not staged_bad and staged.get('terminal_failed'):
                state, state_bad = _read_json_safe(out / 'state.json', None)
                if not state_bad and isinstance(state, dict):
                    number = pending['number']
                    try:
                        live = _live_segment_record(state, number)
                    except InputError:
                        live = None
                    if (live is not None and isinstance(pending.get('previous'), dict)
                            and live.get('revision') != pending['revision']
                            and not pending_superseded(live, pending, staged, out=out, number=number)):
                        _rollback_segment_publication(out, path, pending)
            previous_attempt = pending.get('attempt_error')
            task_present = bool(staged.get('task') or (
                staged_bad and isinstance(previous_attempt, dict) and previous_attempt.get('task_present') is True
            ))
            unknown = staged_bad or bool(staged.get('submission_unknown') and not staged.get('task'))
            action = 'manual_check' if unknown else 'new_revision' if staged.get('terminal_failed') else 'resume' if staged.get('task') or pending.get('generated') else 'edit_prompt'
            phase = pending.get('phase') or 'prepare'
            if phase == 'generation' and not staged_bad:
                phase = staged.get('phase')
            pending['error'] = message('segment_attempt_failed', request['lang'], phase=phase, number=pending['number'], revision=pending['revision'])
            pending['attempt_error'] = {'code': 'SEGMENT_ATTEMPT_FAILED', 'phase': phase, 'revision': pending['revision'],
                                        'prompt_format': pending.get('prompt_format'), 'task_present': task_present,
                                        'side_effects': 'unknown' if unknown else 'partial' if staged.get('task') or staged.get('h3') else 'none',
                                        'recovery': {'action': action, 'next_step': message('segment_recovery_' + action, request['lang']), 'retry_bound': 0 if action in ('manual_check', 'new_revision') else 1, 'attempts_used': 1}}
            try:
                write_json(path, pending)
            except OSError as exc:
                try:
                    print(message('segment_attempt_write_failed', request['lang'], path=path, detail=exc),
                          file=sys.stderr)
                except OSError:
                    # A broken stderr must not mask the generation error either.
                    pass
        raise


def _require_readable_context(request, context, *, number=None):
    if context.get('state_unreadable') or context.get('staged_bad'):
        raise InputError('segment_changed', number=number or request.get('segment') or 1)


def require_committed_publication(request):
    _require_unlocked_pending_edit(request, read_context(request))


def _require_unlocked_pending_edit(request, context, *, publishing_error=True):
    locked = pending_edit_locked(request, context)
    _require_readable_context(request, context)
    if locked:
        pending = context['pending']
        staged = context.get('staged') or {}
        out = Path(request['output_dir'])
        if publishing_error and (staged_clip_ready(pending, staged, out_dir=out) or _staged_clip_uncommitted(
            staged, staged_dir=control.safe_staged_dir(out, pending.get("revision")),
            number=pending.get("number"), demo=request.get("demo"),
        )):
            raise InputError('segment_publishing', number=pending['number'])
        raise InputError('segment_locked', number=pending['number'])


def prepare_assembly(request, version, *, defer_unlink=False):
    context = read_context(request)
    _require_unlocked_pending_edit(request, context)
    summary = assembly_status(request)
    if not summary["ready"]:
        raise InputError("assembly_missing")
    if not version or version != summary["version"]:
        raise InputError("assembly_changed")
    out = Path(request["output_dir"])
    unlink_segment_edit = False
    if (context.get("staged") or {}).get("terminal_failed"):
        unlink_segment_edit = reconcile_pending_segment(out, keep_pending=False, supersede=False, defer_unlink=defer_unlink, demo=request.get("demo"))
    reconcile_pending_prompt_rewrite(out, request, archive_single_except=0, clear_all=True)
    write_json(out / "inputs" / "assembly-edit.json", {
        "version": version, "revision": uuid.uuid4().hex, "applied": False})
    return unlink_segment_edit


def assemble(request):
    require_committed_publication(request)
    out = Path(request["output_dir"])
    pending_path = out / "inputs" / "assembly-edit.json"
    pending = read_json(pending_path, {})
    if pending.get("applied"):
        return
    summary = assembly_status(request)
    if not summary["ready"] or summary["version"] != pending.get("version"):
        raise InputError("assembly_changed")
    revision = pending.get("revision")
    if not _valid_revision(revision):
        raise InputError("assembly_changed")
    candidate = control.safe_inputs_child(out, f"assembled-{revision}.mp4")
    backup = control.safe_inputs_child(out, f"previous-film-{revision}.mp4")
    if candidate is None or backup is None:
        raise InputError("assembly_changed")
    final = out / "film.mp4"
    planned = plan_film(request["film"]["shots"], enforce_limit=False)
    control.safe_child_exists(out, final.name)
    control.safe_child_exists(out, "report.md")
    if not pending.get("generated"):
        if _is_drain_only(request):
            raise control.JobPaused(control_path=control.control_file(out))
        control.check_pause(out)
        media.join(clip_paths(request), candidate, cleanup_stale=True, stale_prefix=".assembled-")
        if _probe_video_duration(candidate) <= 0:
            raise InputError("segment_media", path=str(candidate))
        pending["generated"] = True
        write_json(pending_path, pending)
    if control.safe_child_exists(out, final.name) and not control.safe_child_exists(backup.parent, backup.name):
        publish_file(final, backup)
    publish_file(candidate, final)
    if request["demo"]:
        report = message("demo_report", request["lang"], kind="film", mode=request["frames"], segments=len(planned),
                         frames=len([p for p in (out / "frames").glob("*.png") if not p.name.startswith(".")]), seconds=sum(s["seconds"] for s in planned),
                         path=out, video=message("demo_video", request["lang"]))
        notes = film.preflight_report_lines(film.Job(out), request["film"])
        if notes:
            report = report.rstrip() + "\n\n" + "\n".join(notes)
        control.atomic_write_text_safe(out / "report.md", report)
    else:
        film.report(film.Job(out), request["film"], planned, request["frames"], final)
    record_assembly(request)
    pending["applied"] = True
    write_json(pending_path, pending)
    print(message("assembly_done", request["lang"], path=str(final)), flush=True)


def _write_text_atomic(path: Path, content: str):
    control.safe_mkdir_child(path.parent.parent, path.parent.name)
    control.safe_child_exists(path.parent, f'.{path.name}.tmp')
    control.atomic_write_text_safe(path, content)


def _ensure_no_locked_segments(request, context, *, target_number=None):
    _require_readable_context(request, context, number=target_number)
    other = context['pending']
    other_num = other.get('number') if isinstance(other, dict) else None
    if other and not other.get('applied') and (target_number is None or other_num != target_number):
        _require_unlocked_pending_edit(request, context, publishing_error=False)


def _prompt_rewrite_json_max_bytes() -> int:
    limit = control.SAFE_JSON_MAX_BYTES
    return max(1, limit - min(65536, limit // 16))


def _single_segment_prompt_max_bytes() -> int:
    # Segment records persist up to 3x copies (zh, h3_source, prompt_override.text) plus
    # optional unapplied_edit.prompt (4x), and a follow-up segment-edit.json or
    # prompt-rewrite.json embeds previous + the new prompt (5x). Capping one prompt to
    # 1/6 of the edit cap ensures accepted prompts never lock out follow-up edits/rewrites.
    return max(1, _prompt_rewrite_json_max_bytes() // 6)


def _validate_single_segment_prompt_size(prompt_text: str, *, field: str = 'prompt') -> None:
    max_bytes = _single_segment_prompt_max_bytes()
    encoded_len = len(json.dumps(prompt_text, ensure_ascii=False).encode('utf-8'))
    if encoded_len > max_bytes:
        raise InputError(
            'invalid',
            field=field,
            value=str(encoded_len),
            reason='number',
            low=0,
            high=max_bytes,
        )


def _validate_projected_state_json_size(out: Path, delta_bytes: int, *, field: str = 'prompt') -> None:
    st_path = control.safe_output_child(out, 'state.json')
    cur_bytes = st_path.stat().st_size if st_path is not None and st_path.is_file() else 0
    state_cap = control.effective_state_json_max_bytes()
    budget = max(1, state_cap - min(65536, state_cap // 16))
    projected = cur_bytes + max(0, int(delta_bytes))
    if projected > budget:
        raise InputError(
            'invalid',
            field=field,
            value=str(projected),
            reason='number',
            low=0,
            high=budget,
        )


def _projected_segment_state_delta(prompt_text: str, previous: dict | None) -> int:
    prompt_bytes = len(json.dumps(prompt_text, ensure_ascii=False).encode('utf-8'))
    prev_bytes = len(json.dumps(previous, ensure_ascii=False).encode('utf-8')) if previous else 0
    # Worst case covers zh, h3_source, prompt_override.text, h3/clip_prompts, and unapplied_edit.
    return max(0, 5 * prompt_bytes + 8192 - prev_bytes)


def _validate_rewrite_json_size(payload: dict, *, field: str = 'prompt') -> None:
    max_bytes = _prompt_rewrite_json_max_bytes()
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
    if len(encoded) > max_bytes:
        raise InputError(
            'invalid',
            field=field,
            value=str(len(encoded)),
            reason='number',
            low=0,
            high=max_bytes,
        )


def prepare_rewrite_segment(request, number, *, prompt=None, prompt_format=None, prompt_version=None, edited=None, defer_unlink=False):
    selected_segment(request, number)
    out = Path(request['output_dir'])
    film._recover_redo_backups(out, out / 'state.json')
    context = read_context(request)
    _ensure_no_locked_segments(request, context, target_number=number)
    _require_unlocked_pending_edit(request, context)
    previous = context['records'].get(str(number - 1), {})
    pending, staged = attempt_record(request, context, number)
    _require_readable_context(request, context, number=number)
    if segment_mutation_locked(out, number, previous, pending, staged, demo=request.get("demo")):
        raise InputError('segment_locked', number=number)
    path = visible_file(out, f'clips/seg{number}.mp4', context)
    current = clip_version(path, out) if path else None
    pair = prompt_pair(previous, out, number, context)
    previous_with_pair = {**previous, 'zh': pair['source'], 'h3': pair['h3']}
    automatic = automatic_inputs(request, number, context)
    rw_pending = pending_rewrite_for_segment(context, number)
    is_edited = edited if edited is not None else any(value is not None for value in (prompt, prompt_format, prompt_version))
    if is_edited:
        for field, value, valid in (
                ('prompt', prompt, isinstance(prompt, str) and bool(prompt.strip())),
                ('prompt_format', prompt_format, prompt_format == 'source'),
                ('prompt_version', prompt_version, isinstance(prompt_version, str) and bool(prompt_version))):
            if not valid:
                expected_msg_id = 'segment_expected_prompt' if field == 'prompt' else ('segment_expected_prompt_version' if field == 'prompt_version' else 'segment_expected_prompt_format')
                raise InputError('segment_value', field=field, value=json.dumps(value, ensure_ascii=False)[:100],
                                 expected='source' if field == 'prompt_format' else message(expected_msg_id, request['lang']))
        if prompt_version != segment_prompt_version(previous_with_pair, current, pending, reference_version=automatic['reference_version'], rewrite_pending=rw_pending):
            raise InputError('segment_prompt_changed', field='prompt_version', number=number)
        source_text = prompt.strip()
    else:
        if pending or _visible_unapplied_edit(previous) or rw_pending:
            raise InputError('segment_prompt', number=number)
        effective_default = (pair['source'] or automatic['source']) if (current or film.frozen_segment(previous)) else (film.segment_prompt_text(previous, automatic['source']) or pair['source'])
        source_text = effective_default.strip()
        if not source_text:
            raise InputError('segment_prompt', number=number)
    if is_edited:
        _validate_single_segment_prompt_size(source_text, field='prompt')
    _validate_projected_state_json_size(out, _projected_segment_state_delta(source_text, previous), field='prompt')
    revision = uuid.uuid4().hex
    _validate_rewrite_json_size({
        'mode': 'single',
        'revision': revision,
        'targets': [{'number': number, 'prompt': source_text, 'previous': _rewrite_baseline(previous)}],
        'completed': [],
        'errors': {},
        'applied': False,
    }, field='prompt')
    unlink_segment_edit = False
    existing_seg = read_json(out / 'inputs' / 'segment-edit.json', {})
    same_edit = bool(existing_seg and not existing_seg.get('applied') and existing_seg.get('number') == number)
    if existing_seg and not existing_seg.get('applied') and not same_edit:
        unlink_segment_edit = reconcile_pending_segment(out, keep_pending=False, supersede=False, defer_unlink=defer_unlink, demo=request.get("demo"))
    rewrite_path = out / 'inputs' / 'prompt-rewrite.json'
    previous_rewrite = None
    if same_edit and not current:
        _, previous_rewrite = control.safe_read_child_bytes(
            rewrite_path.parent, rewrite_path.name, max_bytes=control.SAFE_JSON_MAX_BYTES,
        )
    reconcile_pending_prompt_rewrite(out, request, archive_single_except=number, clear_all=True)
    clipless_update = None
    if same_edit:
        idx_str = str(number - 1)
        staged_rec, staged_bad = _read_staged_segment(out, existing_seg, idx_str)
        if current and not staged_bad and staged_rec.get('terminal_failed'):
            reconcile_pending_segment(out, defer_unlink=True, demo=request.get("demo"))
        if not current:
            if staged_bad:
                raise InputError('segment_changed', number=number)
            superseded = pending_superseded(previous, existing_seg, staged_rec, out=out, number=number)
            if not superseded or staged_rec.get('terminal_failed'):
                fjob = film.Job(out)
                cur_rec = dict(fjob.state['segs'].get(idx_str) or {})
                updated_live = False
                if superseded:
                    updated_live = _mark_failed_staged_billing(cur_rec, existing_seg, staged_rec, out=out)
                elif staged_rec.get('terminal_failed'):
                    updated_live = True
                    _reconcile_failed_clipless_segment(cur_rec, existing_seg, staged_rec, out=out)
                elif not staged_rec.get('task') and not staged_rec.get('submission_unknown'):
                    updated_live = True
                    _clear_clipless_attempt(cur_rec)
                    cur_rec.pop('error', None)
                if updated_live:
                    fjob.state['segs'][idx_str] = cur_rec
                    clipless_update = fjob
        unlink_segment_edit = True
    latest_rec = (
        clipless_update.state['segs'][str(number - 1)] if clipless_update is not None
        else read_json(out / 'state.json', {'segs': {}}).get('segs', {}).get(str(number - 1), {})
    )
    rewrite_doc = {
        'mode': 'single',
        'revision': revision,
        'targets': [{'number': number, 'prompt': source_text, 'previous': _rewrite_baseline(latest_rec)}],
        'completed': [],
        'errors': {},
        'applied': False,
    }
    _validate_rewrite_json_size(rewrite_doc, field='prompt')
    if clipless_update is None:
        write_json(rewrite_path, rewrite_doc)
    else:
        try:
            write_json(rewrite_path, rewrite_doc)
            control.fsync_directory(rewrite_path.parent)
            clipless_update.save(durable=True)
        except OSError:
            try:
                if previous_rewrite is None:
                    control.safe_unlink_child(rewrite_path.parent, rewrite_path.name)
                else:
                    control.atomic_write_bytes_safe(rewrite_path, previous_rewrite)
            except OSError:
                pass
            raise
    if same_edit and not defer_unlink:
        control.safe_unlink_child(out / 'inputs', 'segment-edit.json')
        control.fsync_directory(out / 'inputs')
    return (revision, unlink_segment_edit) if defer_unlink else revision


def prepare_rewrite_prompts(request, scope='missing', *, defer_unlink=False):
    if scope not in ('missing', 'all'):
        raise InputError('segment_value', field='scope', value=json.dumps(scope, ensure_ascii=False)[:100],
                         expected=message('segment_expected_scope', request['lang']))
    out = Path(request['output_dir'])
    film._recover_redo_backups(out, out / "state.json")
    context = read_context(request)
    _ensure_no_locked_segments(request, context)
    planned = plan_film(request['film']['shots'])
    for seg in planned:
        number = seg['idx'] + 1
        rec = context['records'].get(str(seg['idx']), {})
        pending, staged = attempt_record(request, context, number)
        _require_readable_context(request, context, number=number)
        if segment_mutation_locked(out, number, rec, pending, staged, demo=request.get("demo")):
            raise InputError('segment_locked', number=number)
    raw_pending = context['pending']
    pending_source_override = {}
    if raw_pending and not raw_pending.get('applied') and isinstance(raw_pending.get('number'), int):
        active_pending, _ = attempt_record(request, context, int(raw_pending['number']))
        has_newer_rw = bool(pending_rewrite_for_segment(context, int(raw_pending['number'])))
        if (active_pending and not has_newer_rw
                and active_pending.get('prompt_format') == 'source'
                and isinstance(active_pending.get('prompt'), str)
                and active_pending['prompt'].strip()):
            pending_source_override[int(active_pending['number'])] = active_pending['prompt'].strip()
    def _collect_batch_targets(ctx):
        items = []
        for seg in planned:
            number = seg['idx'] + 1
            rec = ctx['records'].get(str(seg['idx']), {})
            pair = prompt_pair(rec, out, number, ctx)
            automatic = automatic_inputs(request, number, ctx)
            unapplied = rec.get('unapplied_edit') or {}
            unapplied_src = (
                (unapplied.get('prompt') if unapplied.get('prompt_format') == 'source' and isinstance(unapplied.get('prompt'), str) else '')
                or pending_source_override.get(number)
                or ''
            ).strip()
            has_clip = has_local_clip(out, f'clips/seg{number}.mp4')
            if scope == 'missing':
                needs_unapplied = bool(unapplied_src and unapplied_src != pair['source'])
                if not needs_unapplied and not segment_needs_h3_rewrite(rec, pair, automatic, has_clip=has_clip):
                    continue
            effective_source = film.segment_prompt_text(rec, automatic['source'])
            source_text = (unapplied_src or effective_source or pair['source']).strip()
            if source_text:
                items.append({'number': number, 'prompt': source_text, 'previous': _rewrite_baseline(rec)})
        return items

    revision = uuid.uuid4().hex
    preview_records = None
    if raw_pending and not raw_pending.get('applied'):
        preview_records, _, _ = preview_reconciled_segments(out, keep_pending=False, supersede=False, demo=request.get("demo"))
    preview_records, _, _ = preview_reconciled_prompt_rewrite(
        out, request, base_records=preview_records, archive_single_except=0,
    )
    preview_ctx = {**context, 'records': preview_records, 'pending': {}, 'prompt_rewrite': {}}
    preview_targets = _collect_batch_targets(preview_ctx)
    _validate_rewrite_json_size({
        'mode': 'batch',
        'scope': scope,
        'revision': revision,
        'targets': preview_targets,
        'completed': [],
        'errors': {},
        'applied': False,
    }, field='prompt')
    batch_delta = sum(
        _projected_segment_state_delta(item['prompt'], preview_ctx['records'].get(str(item['number'] - 1)))
        for item in preview_targets
    )
    _validate_projected_state_json_size(out, batch_delta, field='prompt')
    unlink_segment_edit = False
    if raw_pending and not raw_pending.get('applied'):
        unlink_segment_edit = reconcile_pending_segment(out, keep_pending=False, supersede=False, defer_unlink=defer_unlink, demo=request.get("demo"))
    reconcile_pending_prompt_rewrite(out, request, archive_single_except=0, clear_all=True)
    context = read_context(request)
    if unlink_segment_edit:
        context['pending'] = {}
    rewrite_doc = {
        'mode': 'batch',
        'scope': scope,
        'revision': revision,
        'targets': _collect_batch_targets(context),
        'completed': [],
        'errors': {},
        'applied': False,
    }
    _validate_rewrite_json_size(rewrite_doc, field='prompt')
    write_json(out / 'inputs' / 'prompt-rewrite.json', rewrite_doc)
    return (revision, unlink_segment_edit) if defer_unlink else revision


def _execute_rewrite_targets(request):
    out = Path(request['output_dir'])
    film._recover_redo_backups(out, out / "state.json")
    require_committed_publication(request)
    plan_path = out / 'inputs' / 'prompt-rewrite.json'
    plan_data = read_json(plan_path, {})
    if not plan_data or plan_data.get('revision') != request.get('segment_revision') or not isinstance(plan_data.get('targets'), list):
        raise InputError('segment_changed', number=request.get('segment') or 1)
    if plan_data.get('applied'):
        return
    revision = plan_data['revision']
    targets = list(plan_data.get('targets') or [])
    completed = {int(x) for x in (plan_data.get('completed') or [])}
    pending_items = [item for item in targets if int(item['number']) not in completed]
    planned = plan_film(request['film']['shots'])
    context = read_context(request)
    for item in pending_items:
        automatic_inputs(request, int(item['number']), context)
    job = film.Job(out)
    save_lock = threading.Lock()

    def run_target(item):
        number = int(item['number'])
        if number in completed:
            return False
        seg = planned[number - 1]
        index = str(seg['idx'])
        with save_lock:
            existing_rec = dict(job.state['segs'].get(index) or {})
            if existing_rec.get('revision') == revision and existing_rec.get('h3'):
                edit_path = out / 'inputs' / 'segment-edit.json'
                edit, edit_bad = _read_json_safe(edit_path, {})
                archived = existing_rec.get('unapplied_edit')
                archived_revision = archived.get('revision') if isinstance(archived, dict) else None
                if not edit_bad and edit and not edit.get('applied') and edit.get('number') == number:
                    staged_rec, staged_bad = _read_staged_segment(out, edit, index)
                    same_rev = ((bool(archived_revision) and archived_revision == edit.get('revision'))
                                or failed_staged_billing_transferred(existing_rec, edit, staged_rec))
                    if (not staged_bad and not _staged_edit_requires_recovery(edit, staged_rec, out=out, demo=request.get("demo"))
                            and (same_rev
                                 or pending_superseded(existing_rec, edit, staged_rec, out=out, number=number))):
                        if _mark_failed_staged_billing(existing_rec, edit, staged_rec, out=out):
                            job.state['segs'][index] = existing_rec
                            job.save(durable=True)
                        control.safe_unlink_child(edit_path.parent, edit_path.name)
                        control.fsync_directory(edit_path.parent)
                        if same_rev or failed_staged_billing_transferred(existing_rec, edit, staged_rec):
                            existing_rec.pop('unapplied_edit', None)
                            job.state['segs'][index] = existing_rec
                            job.save(durable=True)
                elif not edit_bad and not edit and archived_revision:
                    existing_rec.pop('unapplied_edit', None)
                    job.state['segs'][index] = existing_rec
                    job.save(durable=True)
                _write_text_atomic(out / 'prompts' / f'seg{number}.zh.txt', existing_rec.get('zh') or '')
                _write_text_atomic(out / 'prompts' / f'seg{number}.h3.txt', existing_rec.get('h3') or '')
                completed.add(number)
                (plan_data.get('errors') or {}).pop(str(number), None)
                plan_data['completed'] = sorted(completed)
                write_json(plan_path, plan_data)
                return False
            if _rewrite_target_superseded(existing_rec, item, revision):
                raise InputError('segment_changed', number=number)
        zh_text = item['prompt']
        automatic = context['automatic'][number]
        n_images = len(automatic['pictures'])
        pause_check = control.make_pause_checker(out)
        control.check_pause(out, should_pause=pause_check)
        try:
            if request['demo']:
                from .demo import demo_h3_prompt
                h3_text = demo_h3_prompt(n_images, seg['seconds'], request['film']['aspect'], number)
            else:
                with use_lang(request.get('lang')), control.admission_scope(pause_check):
                    h3_text = film.rewrite.rewrite(zh_text, n_images, seg['seconds'], request['film']['aspect'])
        except control.JobPaused:
            raise
        except BaseException as exc:
            with save_lock:
                plan_data.setdefault('errors', {})[str(number)] = f"{type(exc).__name__}: {exc}"
                write_json(plan_path, plan_data)
            raise
        h3_ref_ver = automatic['reference_version'] if all(p.is_file() for p in automatic['paths']) else None
        with save_lock:
            prev_rec = dict(job.state['segs'].get(index) or {})
            if _rewrite_target_superseded(prev_rec, item, revision):
                raise InputError('segment_changed', number=number)
            rec = dict(prev_rec)
            has_clip = has_local_clip(out, f'clips/seg{number}.mp4')
            if has_clip and 'clip_prompts' not in rec:
                prev_pair = prompt_pair(prev_rec, out, number, context)
                rec['clip_prompts'] = {'zh': prev_pair['source'], 'h3': prev_pair['h3']}
            existing_seg_edit = read_json(out / 'inputs' / 'segment-edit.json', {})
            unlink_seg_edit = bool(existing_seg_edit and not existing_seg_edit.get('applied') and existing_seg_edit.get('number') == number)
            if unlink_seg_edit:
                require_committed_publication(request)
            deferred_clear_unapplied = False
            if unlink_seg_edit:
                staged_rec, staged_bad = _read_staged_segment(out, existing_seg_edit, index)
                if not staged_bad:
                    superseded = pending_superseded(prev_rec, existing_seg_edit, staged_rec, out=out, number=number)
                    if staged_rec.get('terminal_failed'):
                        if has_clip or superseded:
                            _mark_failed_staged_billing(rec, existing_seg_edit, staged_rec, out=out)
                        else:
                            _reconcile_failed_clipless_segment(rec, existing_seg_edit, staged_rec, out=out)
                        deferred_clear_unapplied = failed_staged_billing_transferred(rec, existing_seg_edit, staged_rec)
                    elif not superseded and not has_clip and not staged_rec.get('task') and not staged_rec.get('submission_unknown'):
                        _clear_clipless_attempt(rec)
            rec['zh'] = zh_text
            rec['h3'] = h3_text
            rec['h3_source'] = zh_text
            rec['h3_reference_version'] = h3_ref_ver
            rec['pics'] = [p['kind'] for p in automatic['pictures']]
            rec['revision'] = revision
            rec['manual_rewrite'] = True
            if zh_text != automatic['source']:
                rec['prompt_override'] = {'format': 'source', 'text': zh_text, 'source_version': automatic['source_version']}
            else:
                rec.pop('prompt_override', None)
            if not deferred_clear_unapplied:
                rec.pop('unapplied_edit', None)
            if not rec.get('terminal_failed') and not rec.get('task') and not rec.get('submission_unknown'):
                rec.pop('error', None)
                rec.pop('error_code', None)
                rec.pop('attempt_blocked', None)
            job.state['segs'][index] = rec
            job.save(durable=True)
            _write_text_atomic(out / 'prompts' / f'seg{number}.zh.txt', zh_text)
            _write_text_atomic(out / 'prompts' / f'seg{number}.h3.txt', h3_text)
            if unlink_seg_edit:
                control.safe_unlink_child(out / 'inputs', 'segment-edit.json')
                control.fsync_directory(out / 'inputs')
                if deferred_clear_unapplied:
                    rec.pop('unapplied_edit', None)
                    job.save(durable=True)
            completed.add(number)
            (plan_data.get('errors') or {}).pop(str(number), None)
            plan_data['completed'] = sorted(completed)
            write_json(plan_path, plan_data)
            job.log('prompt rewrite', f'seg{number}', f'{n_images} pictures')
            print(message('segment_rewrite_done', request['lang'], number=number), flush=True)
        return True

    if _is_drain_only(request):
        raise control.JobPaused(control_path=control.control_file(out))
    if len(pending_items) <= 1 or request['demo']:
        for item in pending_items:
            run_target(item)
    else:
        abort = threading.Event()
        pause_check = control.make_pause_checker(out)

        def guarded(item):
            if abort.is_set():
                return
            try:
                control.check_pause(out, should_pause=pause_check)
                run_target(item)
            except BaseException:
                abort.set()
                raise

        pool = ThreadPoolExecutor(min(3, len(pending_items)))
        first_error = None
        try:
            futures = [pool.submit(guarded, item) for item in pending_items]
            for future in futures:
                try:
                    future.result()
                except BaseException as exc:
                    first_error = film._prefer_error(first_error, exc)
                    abort.set()
                    for pending_future in futures:
                        pending_future.cancel()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        if first_error is not None:
            raise first_error
        if pause_check is not None and pause_check() and len(completed) < len(targets):
            raise control.JobPaused(control_path=control.control_file(out))

    plan_data['applied'] = True
    write_json(plan_path, plan_data)
    if plan_data.get('mode') == 'batch':
        if targets:
            print(message('segments_rewrite_done', request['lang'], count=len(targets)), flush=True)
        else:
            print(message('segments_rewrite_none', request['lang']), flush=True)


def rewrite_segment(request):
    _execute_rewrite_targets(request)


def rewrite_prompts(request):
    _execute_rewrite_targets(request)


if __name__ == "__main__":
    try:
        request = control.load_worker_request(sys.argv[1])
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    handlers = {
        "segment": regenerate,
        "assemble": assemble,
        "rewrite_segment": rewrite_segment,
        "rewrite_prompts": rewrite_prompts,
    }
    handler = handlers.get(request.get("operation"))
    if handler is None:
        raise SystemExit(f"Unsupported segments worker operation: {request.get('operation')}")
    try:
        handler(request)
    except control.JobPaused as exc:
        control.emit_paused_diagnostic(exc, job_dir=Path(request["output_dir"]), lang=request.get("lang"))
        raise SystemExit(control.EXIT_CODE_PAUSED) from exc
