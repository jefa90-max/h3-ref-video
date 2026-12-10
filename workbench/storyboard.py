"""Review individual frames using the original film/frames APIs, never a second generator."""
import json
import hashlib
import os
import stat
import sys
from pathlib import Path

from h3ref import config, control, film, frames, staging
from h3ref.i18n import use_lang
from .i18n import InputError, message
from .inputs import film_refs, plan_film
from .jobs import _frame_edit_has_billing, _require_discardable_frame_edit, _valid_frame_key, write_json


def _is_drain_only(request) -> bool:
    return bool(request.get("drain_only") or os.environ.get("H3_DRAIN_ONLY") == "1")


def read_json(path, default):
    require_dict = isinstance(default, dict)
    if Path(path).name == "state.json":
        parsed, bad = control.safe_read_state_json(path, require_dict=require_dict)
    else:
        parsed, bad = control.safe_read_json(path, require_dict=require_dict)
    if bad:
        raise OSError(f"Unreadable JSON file: {path}")
    if parsed is None:
        return default
    return parsed


def read_json_safe(path, default, *, reader=None):
    """Read JSON without crashing snapshot paths on corrupt/truncated files; returns (data, unreadable)."""
    load = read_json if reader is None else reader
    try:
        raw = load(path, default)
    except (OSError, ValueError):
        return default, True
    if isinstance(default, dict) and not isinstance(raw, dict):
        return default, True
    return raw, False


def _film_source_name(out: Path, demo: bool) -> str:
    if demo:
        demo_path = control.safe_inputs_child(out, "demo-film.json")
        if demo_path is None:
            raise OSError("Unsafe inputs/demo-film.json")
        if demo_path.exists():
            return "demo-film.json"
    return "film.json"


def load_film_safe(out: Path, filename: str, *, check_images: bool = True, normalized_times: bool = False,
                   enforce_limit: bool = True) -> dict:
    """Safely load inputs/<filename> without following symlinks, blocking on FIFOs, or exceeding SAFE_JSON_MAX_BYTES."""
    safe_source = control.safe_inputs_child(out, filename)
    if safe_source is None:
        raise OSError(f"Unsafe film path: {filename}")
    raw_doc, bad = control.safe_read_json(safe_source, require_dict=True)
    if bad or raw_doc is None:
        raise OSError(f"Unreadable film file: {safe_source}")
    return film._load_script(raw_doc, safe_source, check_images=check_images, normalized_times=normalized_times,
                             enforce_limit=enforce_limit)


def plan(request, check_images=True, *, records=None, enforce_limit=False):
    out = Path(request["output_dir"])
    source_name = "demo-film.json" if request["demo"] else "film.json"
    try:
        script = load_film_safe(out, source_name, check_images=check_images, normalized_times=True,
                                enforce_limit=enforce_limit)
        segments = film.plan(script["shots"], enforce_limit=enforce_limit)
    except (SystemExit, film.FilmValidationError, OSError, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        raise InputError("film_invalid", detail=str(exc)) from exc
    resolve_cache: dict[str, str] = {}
    pictures = {s["idx"]: film_refs(script, s, request["frames"], resolve_cache=resolve_cache) for s in segments}
    wanted = [(s["idx"], p["shot"]) for s in segments for p in pictures[s["idx"]] if p["kind"] == "frame"]
    descriptions = []
    records = frame_records(request) if records is None else records
    fe_path = control.safe_inputs_child(out, "frame-edit.json")
    if fe_path is None:
        raise OSError("Unsafe inputs/frame-edit.json")
    pending, _ = read_json_safe(fe_path, {})
    active_pending = pending if pending and not pending.get("applied") else {}
    compositions = film.saved_compositions(records, reference_versions=film.frame_reference_versions(script, segments, records, resolve_cache=resolve_cache))
    all_cast = script.get("cast") or []
    all_groups = film.group_cast_by_picture(all_cast, all_cast, resolve_cache=resolve_cache)
    character_names = {}
    for g in all_groups:
        character_names[g["path"]] = g["name"]
        if g["path"]:
            character_names[staging.canonical_path_key(g["path"], resolve_cache)] = g["name"]
    for segment, shot in wanted:
        key = f"s{segment + 1}-{shot + 1}"
        pending_for_key = active_pending if active_pending.get("key") == key else {}
        who = [c for c in all_cast if film.in_shots(c, [segments[segment]["shots"][shot]])]
        default_char_paths = [g["path"] for g in film.group_cast_by_picture(who, all_cast, resolve_cache=resolve_cache)]
        raw_characters = pending_for_key.get("character_reference_paths",
                                             records.get(key, {}).get("character_reference_paths", default_char_paths))
        characters = film.deduplicate_paths(raw_characters, resolve_cache=resolve_cache)
        references = ([{"kind": "board", "path": script["board"], "name": ""}] if script.get("board") else [])
        references += [{"kind": "character", "path": p, "name": character_names.get(p) or character_names.get(staging.canonical_path_key(p, resolve_cache), "")} for p in characters]
        cached = records.get(key, {})
        composition = compositions.get(key) or (cached.get("composition") if not staging.is_structured(cached.get("composition")) else None)
        with use_lang(request.get("lang")):
            prompt = pending_for_key.get("prompt") or cached.get("prompt") or frames.prompt(
                script, segments[segment]["shots"][shot], who, bool(script.get("board")), composition, resolve_cache=resolve_cache,
            )
        descriptions.append({"key": key, "segment": segment + 1, "shot": shot + 1, "prompt": prompt,
                             "references": references, "reference_paths": [r["path"] for r in references],
                             "path": str(out / "frames" / f"{key}.png")})
    return script, segments, pictures, descriptions


def _finite_cost(value):
    return frames.finite_nonnegative_number(value)


def frame_records(request, *, strict: bool = False):
    out = Path(request["output_dir"])
    path = (
        control.safe_inputs_child(out, "demo-frames.json")
        if request["demo"]
        else control.safe_output_child(out, "state.json")
    )
    if path is None:
        if strict:
            raise OSError(f"Unsafe frame records path under {out}")
        return {}
    raw, bad = read_json_safe(path, {"frames": {}})
    if bad:
        if strict:
            raise OSError(f"Unreadable frame records: {path}")
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise OSError(f"Invalid frame records object: {path}")
        return {}
    frames_map = raw.get("frames", {})
    if not isinstance(frames_map, dict):
        if strict:
            raise OSError(f"Invalid frames map in {path}")
        return {}
    if strict and any(not isinstance(value, dict) for value in frames_map.values()):
        raise OSError(f"Invalid frame record in {path}")
    return {k: v for k, v in frames_map.items() if isinstance(v, dict)}


def frame_unlock_token(key, *, state_record=None, pending_record=None):
    if any(record is not None and not isinstance(record, dict) for record in (state_record, pending_record)):
        return None
    pending_unknown = bool(
        pending_record and not pending_record.get("applied") and pending_record.get("key") == key
        and pending_record.get("submission_unknown") and not pending_record.get("task")
    )
    state_unknown = bool(state_record and state_record.get("submission_unknown") and not state_record.get("task"))
    if not pending_unknown and not state_unknown:
        return None
    fields = ("revision", "submission_attempt", "prompt", "error")
    try:
        signature = json.dumps({
            "key": key,
            "pending": [pending_record.get(field) for field in fields] if pending_unknown else None,
            "state": [state_record.get(field) for field in fields] if state_unknown else None,
        }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(signature).hexdigest()[:24]


def character_references(request, identifier):
    out = Path(request["output_dir"])
    try:
        source_name = _film_source_name(out, bool(request["demo"]))
        script = load_film_safe(out, source_name, check_images=False, normalized_times=True, enforce_limit=False)
    except (SystemExit, film.FilmValidationError, OSError, ValueError, TypeError, KeyError) as exc:
        raise InputError("film_invalid", detail=str(exc)) from exc
    references = []
    groups = film.group_cast_by_picture(script.get("cast") or [], script.get("cast") or [])
    for index, group in enumerate(groups):
        path = Path(group["path"]).expanduser().resolve()
        url = f"/api/jobs/{identifier}/characters/{index}?v={path.stat().st_mtime_ns}" if path.is_file() else None
        references.append({"kind": "character", "path": str(path), "name": group["name"], "url": url})
    return references


def unsubmitted_frame_pending(pending: dict) -> bool:
    return bool(pending and not pending.get("applied") and not pending.get("downloaded")
                and not pending.get("task") and not pending.get("submission_unknown")
                and not pending.get("submission_unlocked"))


def frame_edit_task_pending(pending: dict) -> bool:
    return bool(pending and not pending.get("applied") and pending.get("task")
                and not pending.get("task_failed") and not pending.get("moderation_error"))


def can_edit_frames(request, status):
    if status not in ("succeeded", "failed", "interrupted", "paused", "stopped"):
        return False
    out = Path(request["output_dir"])
    fe_path = control.safe_inputs_child(out, "frame-edit.json")
    if fe_path is None:
        return False
    pending, bad = read_json_safe(fe_path, {})
    if bad or (
        pending and not pending.get("applied")
        and (
            pending.get("downloaded")
            or frame_edit_task_pending(pending)
            or (pending.get("submission_unknown") and not pending.get("task"))
        )
    ):
        return False
    if pending and not pending.get("applied") and not request.get("demo"):
        try:
            _require_discardable_frame_edit(out, pending, "frame_operation")
        except InputError:
            return False
    return status == "succeeded" or request.get("operation") != "frame" or bool(
        pending.get("moderation_error") or pending.get("task_failed") or pending.get("submission_unlocked")
        or unsubmitted_frame_pending(pending)
    )


def _cached_mtime_ns(path_str, cache):
    if path_str not in cache:
        path = Path(path_str)
        try:
            st = path.stat()
            cache[path_str] = st.st_mtime_ns if stat.S_ISREG(st.st_mode) else None
        except OSError:
            cache[path_str] = None
    return cache[path_str]


def view(request, artifacts, editable, identifier=None, failed_only=False, *, records=None):
    out = Path(request["output_dir"])
    source_name = "demo-film.json" if request["demo"] else "film.json"
    safe_source = control.safe_inputs_child(out, source_name)
    if safe_source is None:
        raise OSError(f"Unsafe film path: {source_name}")
    if not safe_source.exists():
        return []
    records = frame_records(request, strict=True) if records is None else records
    if not isinstance(records, dict) or any(not isinstance(rec, dict) for rec in records.values()):
        raise OSError("Invalid frame records")
    fe_path = control.safe_inputs_child(out, "frame-edit.json")
    if fe_path is None:
        raise OSError("Unsafe inputs/frame-edit.json")
    pending, bad = read_json_safe(fe_path, {})
    if bad:
        raise OSError("Unreadable inputs/frame-edit.json")
    active_pending = pending if pending and not pending.get("applied") else {}
    _, _, _, descriptions = plan(request, check_images=False, records=records)
    urls = {a["path"]: a["url"] for a in artifacts if a["kind"] == "image"}
    stat_cache = {}
    for description in descriptions:
        rec = records.get(description["key"], {})
        pending_for_key = active_pending if active_pending.get("key") == description["key"] else {}
        missing = [p for p in description["reference_paths"] if _cached_mtime_ns(p, stat_cache) is None]
        error = pending_for_key.get("error") or pending_for_key.get("moderation_error") or rec.get("error") or rec.get("moderation_error")
        pending_reuses_rejected = bool(
            pending_for_key and rec.get("moderation_error")
            and frames.without_anchor_reference(pending_for_key.get("prompt", "")).strip()
            == frames.without_anchor_reference(rec.get("failed_prompt") or rec.get("prompt", "")).strip()
        )
        moderation_failed = bool(
            pending_for_key.get("moderation_error")
            or (rec.get("moderation_error") and (not pending_for_key or pending_reuses_rejected))
        )
        unsubmitted = unsubmitted_frame_pending(pending_for_key)
        if pending_for_key.get("submission_unlocked") and not error:
            error = message("frame_submission_unlocked", request.get("lang") or "en")
        available = description["path"] in urls or bool(error) or unsubmitted
        task_pending = frames.task_pending(rec) or frame_edit_task_pending(pending_for_key)
        unlock_token = frame_unlock_token(description["key"], state_record=rec, pending_record=pending_for_key)
        submission_unknown = any(
            saved.get("submission_unknown") and not saved.get("task") for saved in (rec, pending_for_key)
        )
        can_edit = (editable and available and not task_pending and not submission_unknown
                    and not active_pending.get("downloaded") and (not failed_only or bool(error) or unsubmitted))
        raw_prompt = pending_for_key.get("prompt") or rec.get("failed_prompt") or rec.get("prompt", description["prompt"])
        description.update(prompt=frames.without_anchor_reference(raw_prompt),
                           url=urls.get(description["path"]), error=error,
                           cny=_finite_cost(rec.get("cny")),
                           moderation_failed=moderation_failed, unlock_token=unlock_token,
                           task_pending=task_pending, submission_unknown=submission_unknown,
                           editable=can_edit and not missing, missing_references=missing,
                           references_editable=can_edit)
        for index, reference in enumerate(description["references"]):
            mtime_ns = _cached_mtime_ns(reference["path"], stat_cache)
            reference["url"] = (f"/api/jobs/{identifier}/frames/{description['key']}/references/{index}?v={mtime_ns}"
                                if identifier and mtime_ns is not None else None)
    return descriptions


def review_state(out, *, strict: bool = False):
    out_path = Path(out)
    review_path = control.safe_inputs_child(out_path, "review.json")
    if review_path is None:
        if strict:
            raise OSError(f"Unsafe review.json path under {out_path}")
        saved, rev_bad = {"dirty_segments": []}, True
    else:
        saved, rev_bad = read_json_safe(review_path, {"dirty_segments": []})
        if strict and rev_bad:
            raise OSError(f"Unreadable review.json: {review_path}")
    dirty = saved.get("dirty_segments")
    if not isinstance(dirty, list):
        if strict and dirty is not None:
            raise OSError(f"Invalid dirty_segments in {review_path}")
        saved = {**saved, "dirty_segments": []}
    else:
        valid_dirty = [x for x in dirty if type(x) is int and x > 0]
        if strict and len(valid_dirty) != len(dirty):
            raise OSError(f"Invalid dirty_segments in {review_path}")
        saved = {**saved, "dirty_segments": valid_dirty}
    req_path = control.safe_inputs_child(out_path, "request.json")
    if req_path is None:
        if strict:
            raise OSError(f"Unsafe request.json path under {out_path}")
        request, req_bad = {}, True
    else:
        request, req_bad = read_json_safe(req_path, {})
        if strict and req_bad:
            raise OSError(f"Unreadable request.json: {req_path}")
    skipped_valid = control.valid_reset_skipped_segments(request)
    if skipped_valid and request.get("reset_skipped_segments"):
        try:
            script = request.get("film")
            if not isinstance(script, dict) or not script.get("shots"):
                source = "demo-film.json" if request.get("demo") else "film.json"
                script = load_film_safe(out_path, source, check_images=False, normalized_times=True, enforce_limit=False)
            total = len(film.plan(script["shots"], enforce_limit=False))
            skipped_valid = control.valid_reset_skipped_segments(request, total)
        except (KeyError, TypeError, ValueError, OverflowError, OSError, SystemExit):
            skipped_valid = False
    if not skipped_valid:
        if strict:
            raise OSError(f"Invalid reset_skipped_segments in {req_path}")
        return saved
    if request.get("operation") == "pipeline" and request.get("reset_applied"):
        raw_redo = request.get("redo")
        applied = {x for x in raw_redo if isinstance(x, int) and not isinstance(x, bool)} if isinstance(raw_redo, list) else set()
        skipped = request.get("reset_skipped_segments", [])
        dirty = {number for number in saved["dirty_segments"] if number not in applied}
        # A chained reset may skip a downstream clip that was not itself edited.
        saved["dirty_segments"] = sorted(dirty.union(skipped))
    return saved


def review_status(request, descriptions):
    out = Path(request["output_dir"])
    saved = review_state(out)
    fe_path = control.safe_inputs_child(out, "frame-edit.json")
    if fe_path is None:
        pending, fe_bad = {}, True
    else:
        pending, fe_bad = read_json_safe(fe_path, {})
    active_pending = bool(fe_bad or (pending and not pending.get("applied")))
    versions = []
    for description in descriptions:
        path = Path(description["path"])
        stat = path.stat() if path.is_file() else None
        version = f"{stat.st_mtime_ns}:{stat.st_size}" if stat else None
        description["version"] = version
        versions.append((description["key"], version))
    script = request["film"]
    signature = json.dumps([script, request["frames"], versions], ensure_ascii=False, sort_keys=True)
    version = hashlib.sha256(signature.encode()).hexdigest()
    segments = plan_film(script["shots"], enforce_limit=False)
    total = sum(p["kind"] == "frame" for segment in segments for p in film_refs(script, segment, request["frames"]))
    has_frames = total > 0
    ready = (not active_pending and len(descriptions) == total
             and all(d["version"] and d["url"] and not d.get("error") and not d.get("task_pending") and not d.get("submission_unknown")
                     for d in descriptions))
    complete = ready and saved.get("confirmed_version") == version
    return {"kind": "frames" if has_frames else "script", "total": total, "ready": ready, "version": version,
            "complete": complete,
            "plan": {"title": script.get("title", ""), "seconds": sum(s["seconds"] for s in segments), "segments": segments}}


def _frame_job(out):
    job = film.Job(out)
    for kind in ("frames", "segs"):
        if not isinstance(job.state.setdefault(kind, {}), dict):
            raise OSError(f"Invalid {kind} map in {job.file}")
    return job


def save_frame_failure(request, pending, error, moderation_error):
    out = Path(request["output_dir"])
    if not _valid_frame_key(pending.get("key")):
        raise InputError("frame_operation")
    revision = pending.get("revision")
    task = pending.get("task")
    try:
        staged_has_output = (control.require_nonempty_regular_file(out, f"inputs/frame-{revision}.png")
                             if control.valid_revision(revision) else revision is not None)
    except OSError:
        staged_has_output = True
    pending_billing = dict(pending)
    raw_cny = frames.finite_nonnegative_number(pending.get("cny"))
    film.collapse_prior_billing(pending_billing, distinct=True, has_output=staged_has_output)
    cny = frames.finite_nonnegative_number(pending_billing.get("cny"))
    incoming_complete = (pending_billing.get("billing_complete", True) is True
                         and (cny is not None or not (staged_has_output or pending_billing.get("cny") is not None)))
    has_billing = cny is not None or not incoming_complete or film.has_prior_billing(pending)
    if has_billing and not task and not control.valid_revision(revision):
        raise InputError("frame_operation")
    recovered = {"submission_unknown": False, "submission_attempt": None} if task else {}
    job = _frame_job(out)
    with job.lock:
        entry = job.state["frames"].setdefault(pending["key"], {})
        if not isinstance(entry, dict):
            raise OSError(f"Invalid frame record in {job.file}: {pending['key']}")
        frame_rel = f"frames/{pending['key']}.png"
        try:
            has_live_frame = control.require_nonempty_regular_file(out, frame_rel)
        except OSError:
            has_live_frame = True
        raw_prior_cny = entry.get("prior_cny")
        invalid_prior_cny = raw_prior_cny is not None and frames.finite_nonnegative_number(raw_prior_cny) is None
        prior_incomplete = entry.get("prior_billing_complete", True) is not True
        film.collapse_prior_billing(entry, has_output=has_live_frame)
        other_live = ((frames.task_pending(entry) and entry.get("task") != task)
                      or (entry.get("submission_unknown") and not entry.get("task")))
        bill_by_task = bool(task and not other_live)
        can_bill_by_task = bill_by_task and raw_cny is not None
        billed_revision = control.valid_revision(revision) and entry.get("billed_edit_revision") == revision
        unconfirmed = entry.get("unconfirmed_billing")
        unconfirmed = dict(unconfirmed) if isinstance(unconfirmed, dict) else {}
        late_charge = billed_revision and raw_cny is not None and unconfirmed.get("edit_revision") == revision
        already_billed = (bool(task and entry.get("billed_task") == task)
                          or (billed_revision and not late_charge))
        if has_billing and not already_billed and cny is not None and not can_bill_by_task and not control.valid_revision(revision):
            raise InputError("frame_operation")
        pending.update(error=error, task_failed=True, moderation_error=moderation_error, **recovered)
        write_json(out / "inputs" / "frame-edit.json", pending)
        previous = {**entry}
        if not previous.get("file") and has_live_frame:
            previous["file"] = frame_rel
        incoming = {"cny": raw_cny if billed_revision else cny, "billing_complete": incoming_complete}
        if has_billing and not already_billed:
            entry.update(film.accumulate_billing(previous, incoming))
            if can_bill_by_task:
                entry["billed_task"] = task
                if unconfirmed.get("task") == task:
                    unconfirmed.pop("task", None)
                    unconfirmed.pop("prior_complete", None)
            if control.valid_revision(revision) and (cny is not None or not task):
                entry["billed_edit_revision"] = revision
                if task and raw_cny is None:
                    # Only the historical charge was transferred. A later poll may price the edit.
                    unconfirmed["edit_revision"] = revision
            if late_charge:
                unconfirmed.pop("edit_revision", None)
        elif not incoming_complete:
            entry["billing_complete"] = False
        previous_billing = {**previous, "billing_complete": not (invalid_prior_cny or prior_incomplete)}
        if unconfirmed.get("task") and unconfirmed["task"] == entry.get("task"):
            previous_billing.update(file=None, downloaded=False)
        if unconfirmed.get("task") and not film.accumulate_billing(
            previous_billing, incoming if not already_billed else {"billing_complete": incoming_complete}
        )["billing_complete"]:
            unconfirmed["prior_complete"] = False
        if unconfirmed:
            entry["unconfirmed_billing"] = unconfirmed
        else:
            entry.pop("unconfirmed_billing", None)
        if (not entry.get("file") and not has_live_frame
                and (has_billing or entry.get("cny") is not None or entry.get("billing_complete") is False)):
            entry["file"] = None
        if not other_live:
            entry.update(error=error, task=task, task_failed=True,
                         moderation_error=moderation_error, failed_prompt=pending.get("prompt", ""), **recovered)
        job.save(durable=True)


def frame_edit_conflicts_with_live(pending, live):
    if (live.get("submission_unknown") and not live.get("task")) or (
        frames.task_pending(live) and live.get("task") != pending.get("task")
    ):
        return True
    if control.valid_revision(pending.get("revision")) and live.get("revision") == pending["revision"]:
        return False
    previous = pending.get("previous")
    if not isinstance(previous, dict):
        return False
    fields = ("task", "revision", "file", "cny", "prior_cny", "billed_task", "billed_edit_revision", "unconfirmed_billing")
    return (any(not frames._strict_value_equal(live.get(field), previous.get(field)) for field in fields)
            or any(not frames._strict_value_equal(live.get(field, True), previous.get(field, True))
                   for field in ("billing_complete", "prior_billing_complete")))


def regenerate(request):
    out = Path(request["output_dir"])
    pending_path = control.safe_inputs_child(out, "frame-edit.json")
    pending, bad = control.safe_read_json(pending_path) if pending_path is not None else (None, True)
    if bad or not pending:
        raise InputError("frame_operation")
    if pending.get("applied"):
        return
    revision = pending.get("revision")
    if not _valid_frame_key(pending.get("key")) or not control.valid_revision(revision):
        raise InputError("frame_operation")
    if "previous" in pending and not isinstance(pending["previous"], dict):
        raise InputError("frame_operation")
    live = {}
    job = None
    if not request.get("demo"):
        live = frame_records(request, strict=True).get(pending["key"], {})
        job = _frame_job(out)
        frame_name = f"frames/{pending['key']}.png"
        if live.get("revision") == revision:
            if control.require_nonempty_regular_file(out, frame_name):
                pending["applied"] = True
                if pending.get("task"):
                    pending.update(submission_unknown=False, submission_attempt=None)
                write_json(pending_path, pending)
                control.fsync_directory(pending_path.parent)
                return
            if live.get("file"):
                raise InputError("frame_operation")
    if pending.get("submission_unknown") and not pending.get("task"):
        raise RuntimeError(message("frame_submission_unknown", request["lang"], path=pending_path))
    if pending.get("submission_unlocked") and not pending.get("task"):
        raise RuntimeError(message("frame_submission_unlocked", request["lang"]))
    if pending.get("moderation_error"):
        error = frames.ContentPolicyError(pending["moderation_error"])
        save_frame_failure(request, pending, str(error), pending["moderation_error"])
        raise error
    if pending.get("task_failed"):
        error = pending.get("error") or message("frame_task_failed", request["lang"], task=pending.get("task"), reason="")
        save_frame_failure(request, pending, error, None)
        raise RuntimeError(error)
    if job is not None:
        if frame_edit_conflicts_with_live(pending, live):
            raise InputError("frame_operation")
        if "previous" not in pending:
            pending["previous"] = live
            write_json(pending_path, pending)
            control.fsync_directory(pending_path.parent)
    temporary = control.safe_inputs_child(out, f"frame-{revision}.png")
    backup = control.safe_inputs_child(out, f"previous-frame-{revision}.png")
    if temporary is None or backup is None:
        raise InputError("frame_operation")
    if not pending.get("task") and not pending.get("downloaded") and not request.get("demo"):
        try:
            staged_has_output = control.require_nonempty_regular_file(out, Path("inputs") / temporary.name)
        except OSError as exc:
            raise InputError("frame_operation") from exc
        if staged_has_output or _frame_edit_has_billing(pending):
            raise InputError("frame_operation")
    script, _, _, descriptions = plan(
        request, check_images=False,
        enforce_limit=not request.get("demo") and not _is_drain_only(request) and not pending.get("task") and not pending.get("downloaded"),
    )
    description = next((item for item in descriptions if item["key"] == pending.get("key")), None)
    if not description:
        raise InputError("not_found", value=pending.get("key"))
    target = Path(description["path"])
    control.safe_child_exists(target.parent, target.name)

    settled_cny = None

    def settle(cny, *, failed=False):
        nonlocal settled_cny
        value = frames.finite_nonnegative_number(cny)
        if value is not None:
            settled_cny = value
            if pending.get("task") and pending.get("cny") != value:
                pending["cny"] = value
                write_json(pending_path, pending)
                control.fsync_directory(pending_path.parent)

    def record(**values):
        if values.get("task_failed") and settled_cny is not None:
            values["cny"] = settled_cny
        pending.update(values)
        write_json(pending_path, pending)

    if not pending.get("task") and not pending.get("downloaded"):
        references = description["references"]
        characters = pending.get("character_reference_paths", [r["path"] for r in references if r["kind"] == "character"])
        record(prompt=frames.without_anchor_reference(pending["prompt"]),
               reference_paths=[r["path"] for r in references if r["kind"] == "board"] + characters)

    if not pending.get("downloaded"):
        pause_check = control.make_pause_checker(out)
        if not pending.get("task"):
            if _is_drain_only(request):
                raise control.JobPaused(control_path=control.control_file(out))
            control.check_pause(out, should_pause=pause_check)
        if request["demo"]:
            from .demo import placeholder
            placeholder(temporary, f"{pending['key']} / {pending['revision'][:6]}", script["aspect"], staging_dir=out / "inputs" / ".staging")
            cost = 0
        else:
            # Resume the saved task; a terminal failure waits for a new manual edit.
            try:
                record(error=None)
                published = bool(pending.get("task") and film._published_frame(temporary))
                if pending.get("task"):
                    record(submission_unknown=False, submission_attempt=None)
                if pending.get("task") and not published:
                    status = frames.poll(pending["task"])
                    if status["state"] in ("done", "failed"):
                        settle(status.get("cny"))
                    if status["state"] == "failed":
                        if status.get("moderation_failed") or frames.is_moderation_error(status.get("error")):
                            raise frames.ContentPolicyError(status.get("error"))
                        record(task_failed=True, error=str(status.get("error")))
                        raise RuntimeError(str(status.get("error")))
                draw_options = {"published": True} if published else {}
                with control.admission_scope(pause_check if not pending.get("task") else None):
                    cost = frames.draw(pending["prompt"], [Path(p) for p in pending.get("reference_paths", description["reference_paths"])], script["aspect"], temporary,
                                       record=record, task=pending.get("task"), settle=settle, **draw_options)
            except control.JobPaused:
                raise
            except frames.ContentPolicyError as exc:
                if settled_cny is not None:
                    pending["cny"] = settled_cny
                save_frame_failure(request, pending, str(exc), exc.reason)
                raise
            except (Exception, SystemExit) as exc:
                if pending.get("task_failed"):
                    if settled_cny is not None:
                        pending["cny"] = settled_cny
                    save_frame_failure(request, pending, str(exc), None)
                else:
                    record(error=str(exc))
                raise
        final_cost = cost if cost is not None else frames.finite_nonnegative_number(pending.get("cny"))
        record(downloaded=True, cny=final_cost, billing_complete=final_cost is not None)

    # Persist invalidation before swapping pixels. A crash can resume this transaction
    # without paying again; the old image stays available until download succeeds.
    review = review_state(out, strict=True)
    review["dirty_segments"] = sorted(set(review["dirty_segments"]) | {description["segment"]})
    review.pop("confirmed_version", None)
    write_json(out / "inputs" / "review.json", review)
    if control.safe_child_exists(temporary.parent, temporary.name):
        control.safe_mkdir_child(out, "frames")
        if "backup_ready" not in pending:
            if control.safe_child_exists(target.parent, target.name):
                control.atomic_copy_regular_file(out, Path("frames") / target.name, backup)
                record(backup_ready=True)
            else:
                record(backup_ready=False)
            control.fsync_directory(pending_path.parent)
        control.atomic_copy_regular_file(out, Path("inputs") / temporary.name, target)
        control.safe_unlink_child(temporary.parent, temporary.name)
        control.fsync_directory(temporary.parent)
    if not control.safe_child_exists(target.parent, target.name):
        raise RuntimeError(message("frame_missing", request["lang"], path=target))
    previous = dict(pending.get("previous", live))
    if not request.get("demo") and not previous.get("file") and pending.get("backup_ready"):
        try:
            has_backup = control.require_nonempty_regular_file(out, Path("inputs") / backup.name)
        except OSError:
            has_backup = True
            previous["billing_complete"] = False
        if has_backup:
            previous["file"] = str(target)
    film.collapse_prior_billing(previous)
    incoming = {**pending, "downloaded": True}
    raw_cny = frames.finite_nonnegative_number(pending.get("cny"))
    task = pending.get("task")
    film.collapse_prior_billing(incoming, distinct=True)
    billing = film.accumulate_billing(previous, incoming)
    updated = {**previous, **billing, "prompt": pending["prompt"], "file": str(target), "task": pending.get("task"),
               "billed_task": task if raw_cny is not None else None, "revision": pending["revision"],
               "error": None, "moderation_error": None, "failed_prompt": None, "task_failed": False}
    film.clear_prior_billing(updated)
    updated.pop("unconfirmed_billing", None)
    recovered = {"submission_unknown": False, "submission_attempt": None} if pending.get("task") else {}
    updated.update(recovered)
    if "character_reference_paths" in pending:
        updated["character_reference_paths"] = pending["character_reference_paths"]
    if request["demo"]:
        from .jobs import _validate_json_payload_size
        records = frame_records(request, strict=True)
        records[pending["key"]] = updated
        demo_payload = {"frames": records}
        _validate_json_payload_size(demo_payload, field="prompt", max_bytes=control.SAFE_JSON_MAX_BYTES)
        write_json(out / "inputs" / "demo-frames.json", demo_payload)
    else:
        with job.lock:
            # Keep metadata added since the edit was staged while dropping settled billing markers.
            entry = {**job.state["frames"].get(pending["key"], {}), **updated}
            film.clear_prior_billing(entry)
            entry.pop("unconfirmed_billing", None)
            if task and raw_cny is None:
                prior_edit = {field: pending[field] for field in ("prior_cny", "prior_billing_complete") if field in pending}
                film.collapse_prior_billing(prior_edit)
                prior_complete = film.accumulate_billing(previous, prior_edit)["billing_complete"]
                entry["unconfirmed_billing"] = {"task": task, "prior_complete": prior_complete}
            job.state["frames"][pending["key"]] = entry
            job.save(durable=True)
    record(applied=True, **recovered)
    control.fsync_directory(pending_path.parent)
    print(message("frame_done", request["lang"], frame=pending["key"]), flush=True)


def run(request):
    operation = request["operation"]
    out = Path(request["output_dir"])
    drain_only = _is_drain_only(request)
    if not control.valid_reset_skipped_segments(request):
        raise OSError("Invalid reset_skipped_segments in request.json")
    if request.get("reset_skipped_segments"):
        review_state(out, strict=True)
    drain_no_assemble = bool(
        request.get("drain_no_assemble") or os.environ.get("H3_WORKBENCH_DRAIN_NO_ASSEMBLE") == "1"
    )
    if operation == "frames":
        from .jobs import _frame_edit_safe_to_route_away
        pending_path = control.safe_inputs_child(out, "frame-edit.json")
        pending, bad = read_json_safe(pending_path, {}) if pending_path is not None else ({}, True)
        if not _frame_edit_safe_to_route_away(pending, bad, out_dir=out):
            raise InputError("resume")
    if operation == "frame":
        regenerate(request)
    elif request["demo"]:
        from .demo import run as demo_run
        demo_run(request)
    elif operation == "frames":
        script, segments, pictures, _ = plan(request, check_images=not drain_only, enforce_limit=not drain_only)
        job = film.Job(out)
        film.log_created_preflight(job, out / "inputs" / "film.json")
        optimize = bool(request.get("optimize_storyboard", True))
        job.state.update(film_path=str(out / "inputs" / "film.json"), mode=request["frames"], optimize_storyboard=optimize)
        job.save()
        opt_kw = {} if optimize else {"optimize_storyboard": False}
        if drain_only:
            opt_kw["drain_only"] = True
        failures = film.stage_frames(job, script, segments, pictures,
                                     resume_tasks=request.get("resume_frame_tasks", False), **opt_kw)
        print(message("frames_partial", request["lang"], count=len(failures)) if failures else message("frames_ready", request["lang"]), flush=True)
    else:
        # Apply the CLI's --redo rule once, before any new paid generation. Retries
        # use the saved tasks instead of resetting them again with repeated --redo.
        paused = not drain_only and control.should_pause(out)
        if not request.get("reset_applied") and not drain_only and not paused:
            was_active = getattr(film._IN_WORKBENCH_RUNNER, "active", False)
            film._IN_WORKBENCH_RUNNER.active = True
            try:
                locked = film._workbench_activity_locked(out)
            finally:
                film._IN_WORKBENCH_RUNNER.active = was_active
            if locked is not None:
                raise RuntimeError(film.message("segment_publication_pending", path=locked))
            fjob = film.Job(out)
            planned_count = None
            if (request.get("film") or {}).get("shots"):
                try:
                    planned_count = len(film.plan(request["film"]["shots"]))
                except (SystemExit, film.FilmValidationError) as exc:
                    raise InputError("film_invalid", detail=str(exc)) from exc
            elif (out / "inputs" / "film.json").is_file():
                try:
                    planned_count = len(film.plan(load_film_safe(out, "film.json", check_images=False,
                                                                normalized_times=True, enforce_limit=True)["shots"]))
                except (OSError, SystemExit, ValueError, film.FilmValidationError) as exc:
                    raise InputError("film_invalid", detail=str(exc)) from exc
            can_reset = film.unaffected_segment_blocker(
                fjob, request["frames"], request.get("redo", []), planned_count=planned_count,
            ) is None
            paused = control.should_pause(out)
            if can_reset and not paused:
                from . import segments
                redo = request.get("redo", [])
                edit_path = control.safe_inputs_child(out, "segment-edit.json")
                edit, bad = control.safe_read_json(edit_path, require_dict=True) if edit_path is not None else (None, True)
                if bad:
                    raise RuntimeError(film.message("segment_publication_pending", path=out / "inputs" / "segment-edit.json"))
                number = (edit or {}).get("number")
                if edit and not edit.get("applied") and segments._valid_segment_number(number) and any(
                    number == n or (request["frames"] != "shot" and number > n) for n in redo
                ):
                    if not segments.reconcile_pending_segment(out, supersede=True, defer_unlink=True):
                        raise RuntimeError(film.message("segment_publication_pending", path=edit_path))
                    control.safe_unlink_child(out / "inputs", "segment-edit.json")
                    fjob = film.Job(out)
                skipped = film.invalidate_segments(fjob, request["frames"], redo)
                if skipped:
                    request["reset_skipped_segments"] = skipped
                else:
                    request.pop("reset_skipped_segments", None)
                request["reset_applied"] = True
                write_json(out / "inputs" / "request.json", request)
        film._IN_WORKBENCH_RUNNER.active = True
        try:
            opt_kw = {} if request.get("optimize_storyboard", True) else {"optimize_storyboard": False}
            run_redo = None
            if paused:
                opt_kw.update(should_pause=lambda: True, no_assemble=True)
            deferred_redo = bool(request.get("reset_skipped_segments"))
            if drain_only or paused or deferred_redo:
                opt_kw["drain_only"] = True
                opt_kw["resume_frame_tasks"] = True
                if request.get("redo") and not request.get("reset_applied"):
                    run_redo = list(request.get("redo") or [])
            if deferred_redo or (drain_only and (drain_no_assemble or review_state(out, strict=True)["dirty_segments"])):
                opt_kw["no_assemble"] = True
            film.run(out, out / "inputs" / "film.json", request["frames"], run_redo, **opt_kw)
        finally:
            film._IN_WORKBENCH_RUNNER.active = False


if __name__ == "__main__":
    try:
        request = control.load_worker_request(sys.argv[1])
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        run(request)
    except control.JobPaused as exc:
        control.emit_paused_diagnostic(exc, job_dir=Path(request["output_dir"]), lang=request.get("lang"))
        raise SystemExit(control.EXIT_CODE_PAUSED) from exc
    except InputError as exc:
        raise SystemExit(exc.localized(request["lang"])) from exc
    except film.FilmValidationError as exc:
        raise SystemExit(str(exc)) from exc
