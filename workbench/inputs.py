"""Validate web inputs before starting the existing, potentially paid CLI."""
import copy
import json
import math
import os
import tempfile
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from h3ref import config, control, film, frames
from .i18n import InputError


def plan_film(shots, *, enforce_limit: bool = True):
    try:
        return film.plan(shots, enforce_limit=enforce_limit)
    except (SystemExit, ValueError, TypeError, IndexError, KeyError, OverflowError) as exc:
        raise InputError("film_invalid", detail=str(exc)) from exc


def invalid(field, value, reason, **limits):
    raise InputError("invalid", field=field, value=repr(value)[:160], reason=reason, **limits)


def text(value, field, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        invalid(field, value, "text")
    return value.strip()


def choice(value, field, options):
    if not isinstance(value, str) or value not in options:
        invalid(field, value, "choice")
    return value


def number(value, field, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        invalid(field, value, "number", low=low, high=high)
    if isinstance(value, float) and not math.isfinite(value):
        invalid(field, value, "number", low=low, high=high)
    if not low <= value <= high:
        invalid(field, value, "number", low=low, high=high)
    return value


def array(value, field):
    if not isinstance(value, list):
        invalid(field, value, "list")
    return value


def image_path(value, root, demo=False, *, verify=True):
    path = Path(text(value, "picture")).expanduser()
    path = (path if path.is_absolute() else root / path).resolve()
    if not path.is_file():
        if demo:
            return str(path)
        raise InputError("missing_image", path=str(path))
    if verify:
        verify_image(path)
    return str(path)


def verify_image(path):
    try:
        with Image.open(path) as image:
            if image.format not in ("PNG", "JPEG", "WEBP"):
                raise InputError("image", path=str(path))
            image.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError, IndexError, EOFError, ValueError) as exc:
        raise InputError("image", path=str(path)) from exc


def validate(payload, root, *, normalized_times=False, allow_missing_images=None):
    if not isinstance(payload, dict):
        invalid("request", payload, "object")
    job = copy.deepcopy(payload)
    choice(job.get("kind"), "kind", ("one", "film"))
    if not isinstance(job.get("demo"), bool):
        invalid("demo", job.get("demo"), "choice")
    job["output_dir"] = text(job.get("output_dir", ""), "output_dir", empty=True)
    if "output_root" in job:
        job["output_root"] = text(job["output_root"], "output_root")
    job["operation"] = choice(
        job.get("operation", "pipeline"),
        "operation",
        ("pipeline", "frames", "frame", "segment", "assemble", "rewrite_segment", "rewrite_prompts"),
    )
    drain_only = bool(job.get("drain_only"))
    drain_skip = drain_only if allow_missing_images is None else allow_missing_images
    skip_images = bool(job["demo"] or drain_skip)
    verify_images = not drain_skip
    if job["kind"] == "one":
        choice(job["operation"], "operation", ("pipeline",))
        job["prompt"] = text(job.get("prompt"), "prompt")
        seconds = number(job.get("seconds", 12), "seconds", 5, 15)
        if int(seconds) != seconds:
            invalid("seconds", seconds, "choice")
        job["seconds"] = int(seconds)
        job["aspect"] = choice(job.get("aspect", "9:16"), "aspect", config.SIZES)
        images = array(job.get("images", []), "images")
        number(len(images), "images.length", 0 if skip_images else 1, 9)
        job["images"] = [image_path(p, root, skip_images, verify=verify_images) for p in images]
        if job.get("seed") is not None:
            number(job["seed"], "seed", 0, 2 ** 53 - 1)
            if not isinstance(job["seed"], int):
                invalid("seed", job["seed"], "choice")
        if not isinstance(job.get("check", False), bool):
            invalid("check", job["check"], "choice")
    else:
        job["frames"] = choice(job.get("frames", "shot"), "frames", ("shot", "first", "none"))
        if not isinstance(job.get("optimize_storyboard", True), bool):
            invalid("optimize_storyboard", job.get("optimize_storyboard"), "choice")
        job["optimize_storyboard"] = job.get("optimize_storyboard", True)
        base = Path(text(job.get("film_base_dir", "."), "film_base_dir")).expanduser()
        base = (base if base.is_absolute() else root / base).resolve()
        job["film_base_dir"] = str(base)
        script = job.get("film")
        if not isinstance(script, dict):
            invalid("film", script, "object")
        script["aspect"] = choice(script.get("aspect", "9:16"), "aspect", config.SIZES)
        for field in ("title", "look", "setting", "speech"):
            if script.get(field) is not None:
                text(script[field], f"film.{field}", empty=True)
        cast = array(script.get("cast") if script.get("cast") is not None else [], "film.cast")
        for index, person in enumerate(cast):
            if not isinstance(person, dict):
                invalid(f"cast[{index}]", person, "object")
            text(person.get("name"), f"cast[{index}].name")
            text(person.get("look") or "", f"cast[{index}].look", empty=True)
            for alias in array(person.get("aliases") or [], f"cast[{index}].aliases"):
                text(alias, f"cast[{index}].aliases")
            person["picture"] = image_path(person.get("picture"), base, skip_images, verify=verify_images)
        script["cast"] = cast
        if script.get("board"):
            script["board"] = image_path(script["board"], base, skip_images, verify=verify_images)
        shots = array(script.get("shots"), "film.shots")
        limit_shots = config.max_shots()
        if not drain_only and len(shots) > max(2000, limit_shots * 2):
            raise InputError("film_invalid", detail=f"shots>{limit_shots}")
        for index, shot in enumerate(shots):
            prefix = f"shots[{index}]"
            if not isinstance(shot, dict):
                invalid(prefix, shot, "object")
            for field in ("action", "camera", "line"):
                text(shot.get(field) or "", prefix + "." + field, empty=True)
            if not normalized_times and shot.get("start") is not None and shot.get("end") is not None:
                for field in ("start", "end"):
                    raw_val = shot[field]
                    if isinstance(raw_val, bool):
                        invalid(prefix + "." + field, raw_val, "number", low=0, high=3600)
                    try:
                        value = float(raw_val)
                    except (ValueError, TypeError, OverflowError):
                        invalid(prefix + "." + field, raw_val, "number", low=0, high=3600)
                    if not math.isfinite(value) or not 0 <= value <= 3600:
                        invalid(prefix + "." + field, raw_val, "number", low=0, high=3600)
        # Let the CLI own all filtering, rounding and duration rules.
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "film.json"
            source.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
            try:
                loaded = film.load(source, check_images=not skip_images, normalized_times=normalized_times,
                                   enforce_limit=not drain_only)
                planned = film.plan(loaded["shots"], enforce_limit=not drain_only)
            except (SystemExit, ValueError, TypeError, KeyError, OverflowError) as exc:
                raise InputError("film_invalid", detail=str(exc)) from exc
        job["film"] = loaded
        seg_pics = []
        for segment in planned:
            try:
                seg_pics.append((segment, film.refs(loaded, segment, job["frames"])))
            except SystemExit as exc:
                raise InputError("film_invalid", detail=str(exc)) from exc
        if job["frames"] != "none":
            saved_frames = {}
            if (job["output_dir"] and "\x00" not in job["output_dir"]
                    and ".." not in Path(job["output_dir"]).parts):
                out_base = Path(os.path.normpath(str(root)))
                raw_out = Path(job["output_dir"]).expanduser()
                out_cand = Path(os.path.normpath(str(raw_out if raw_out.is_absolute() else (out_base / raw_out))))
                has_rel_symlink = False
                if not raw_out.is_absolute():
                    try:
                        rel_parts = out_cand.relative_to(out_base).parts
                    except ValueError:
                        rel_parts = ()
                    cur = out_base
                    for part in rel_parts:
                        cur = cur / part
                        if control.is_reparse_or_symlink(cur):
                            has_rel_symlink = True
                            break
                state_cand = None if has_rel_symlink else control.safe_output_child(out_cand, "state.json")
                if state_cand is not None:
                    raw_state, _ = control.safe_read_state_json(
                        state_cand,
                        require_dict=True,
                    )
                    raw_frames = raw_state.get("frames") if isinstance(raw_state, dict) else None
                    saved_frames = raw_frames if isinstance(raw_frames, dict) else {}
            for segment, pics in seg_pics:
                seg_idx = segment["idx"]
                for pic in pics:
                    if pic["kind"] != "frame":
                        continue
                    shot_idx = pic["shot"]
                    shot = segment["shots"][shot_idx]
                    fkey = f"s{seg_idx + 1}-{shot_idx + 1}"
                    raw_frame_entry = saved_frames.get(fkey)
                    frame_refs = film.frame_reference_paths(loaded, shot, raw_frame_entry if isinstance(raw_frame_entry, dict) else {})
                    if len(frame_refs) > config.MAX_IMAGES:
                        raise InputError("too_many_references", count=len(frame_refs), limit=config.MAX_IMAGES)
    return job


def video_provider_missing_keys(provider, env):
    if provider == "runninghub":
        return [] if env.get("RUNNINGHUB_API_KEY", "").strip() else ["RUNNINGHUB_API_KEY"]
    try:
        vcfg = config.video_settings(env)
    except ValueError:
        invalid("COMFYUI_URL", "[URL]", "choice")
    missing = []
    if not vcfg["comfyui_url"]:
        missing.append("COMFYUI_URL")
    elif vcfg["comfy_requires_key"] and not vcfg["comfyui_api_key"]:
        missing.append("COMFYUI_API_KEY")
    return missing


def needed_video_providers(job, env):
    from .segments import has_local_clip

    if job.get("demo"):
        return []
    drain_only = bool(job.get("drain_only"))
    try:
        default_provider = config.video_settings(env)["provider"]
    except ValueError:
        if drain_only:
            default_provider = "runninghub"
        else:
            invalid("COMFYUI_URL", "[URL]", "choice")
    operation = job.get("operation", "pipeline")
    out = Path(job["output_dir"]) if job.get("output_dir") else None
    if operation == "segment":
        from . import segments as seg_mod
        from .storyboard import read_json_safe
        segment_num = job.get("segment")
        if isinstance(segment_num, bool) or not isinstance(segment_num, int) or segment_num < 1:
            return [] if drain_only else [default_provider]
        if "_segment_preparation" in job:
            pending = job.get("_segment_preparation") if isinstance(job.get("_segment_preparation"), dict) else {}
        else:
            seg_edit_path = control.safe_inputs_child(out, "segment-edit.json") if out else None
            pending, _ = read_json_safe(seg_edit_path, {}) if seg_edit_path is not None else ({}, bool(out))
        if pending.get("applied"):
            return []
        staged, staged_bad = (
            seg_mod._read_staged_segment(out, pending, str(segment_num - 1))
            if out and pending
            else ({}, False)
        )
        if not staged_bad and (seg_mod.staged_clip_ready(pending, staged, out_dir=out)
                               or seg_mod.staged_download_available(out, pending, staged, segment_num)):
            return []
        if not staged_bad and staged.get("task") and not staged.get("terminal_failed"):
            return [staged.get("provider") or "runninghub"]
        return [] if drain_only or pending.get("generated") else [default_provider]
    if operation != "pipeline":
        return []
    from .storyboard import read_json_safe
    state_file = control.safe_output_child(out, "state.json") if out else None
    state, _ = read_json_safe(state_file, {}) if state_file is not None else ({}, bool(out))
    if job["kind"] == "one":
        if state.get("task") and not state.get("terminal_failed") and not (
            drain_only and out and film.video_download_recorded(state) and has_local_clip(out, "clip.mp4")
        ):
            return [state.get("provider") or "runninghub"]
        if drain_only:
            return []
        if state.get("submission_unknown") and not state.get("task"):
            return [state.get("provider") or default_provider]
        return [default_provider]
    from h3ref.i18n import use_lang
    providers = []
    inflight_providers = []
    with use_lang(job.get("lang")):
        segments = plan_film(job["film"]["shots"], enforce_limit=not drain_only)
        raw_segs = state.get("segs")
        safe_segs = {k: v for k, v in raw_segs.items() if isinstance(v, dict)} if isinstance(raw_segs, dict) else {}
        base_records = dict(job["_reconciled_segs"]) if "_reconciled_segs" in job else dict(safe_segs)
        records = dict(base_records)
        invalidated = set()
        if not drain_only and not job.get("reset_applied"):
            invalidated_map = film.invalidated_segment_records(records, job["frames"], job.get("redo"), job_dir=out)
            invalidated = {int(idx) for idx in invalidated_map}
            records = {**records, **invalidated_map}
        has_blocker = any(
            not (s["idx"] not in invalidated and film.segment_download_complete(out, s["idx"], records.get(str(s["idx"]))))
            and (
                (records.get(str(s["idx"])) or {}).get("terminal_failed")
                or ((records.get(str(s["idx"])) or {}).get("submission_unknown") and not (records.get(str(s["idx"])) or {}).get("task"))
                or (records.get(str(s["idx"])) or {}).get("attempt_blocked")
            )
            for s in segments
        )
        for segment in segments:
            rec = records.get(str(segment["idx"]), {})
            clip_done = segment["idx"] not in invalidated and film.segment_download_complete(out, segment["idx"], rec)
            if not clip_done:
                if rec.get("task") and not rec.get("terminal_failed"):
                    prov = rec.get("provider") or "runninghub"
                    inflight_providers.append(prov)
                    providers.append(prov)
                elif drain_only:
                    continue
                elif rec.get("terminal_failed") or (rec.get("submission_unknown") and not rec.get("task")):
                    fallback_prov = rec.get("provider") or ("runninghub" if rec.get("task") else default_provider)
                    providers.append(fallback_prov)
                elif not has_blocker:
                    providers.append(default_provider)
    if drain_only:
        return list(dict.fromkeys(inflight_providers))
    if has_blocker and inflight_providers:
        return list(dict.fromkeys(inflight_providers))
    if job.get("redo") and not job.get("reset_applied") and not has_blocker:
        providers.append(default_provider)
    return list(dict.fromkeys(providers))


def resumable_comfyui_state(job, env):
    """Return (saved_urls, needs_pool_url) for ComfyUI tasks already bound to a saved endpoint."""
    from .segments import has_local_clip

    if job.get("demo"):
        return [], False
    drain_only = bool(job.get("drain_only"))
    from h3ref import comfy
    vcfg_invalid = False
    try:
        vcfg = config.video_settings(env)
    except ValueError:
        if drain_only:
            vcfg_invalid = True
            vcfg = {"provider": "runninghub", "comfyui_api_key": ""}
        else:
            invalid("COMFYUI_URL", "[URL]", "choice")
    default_provider = vcfg["provider"]
    shared_key = vcfg["comfyui_api_key"]
    operation = job.get("operation", "pipeline")
    out = Path(job["output_dir"]) if job.get("output_dir") else None

    def _valid_saved_url(rec):
        raw = str((rec or {}).get("comfyui_url") or "").strip()
        if not raw:
            return None
        try:
            cleaned = config.validate_endpoint_url(raw, "COMFYUI_URL")
        except ValueError:
            return None
        if not cleaned:
            return None
        key_env = config.drain_video_env(env) if vcfg_invalid else env
        try:
            comfy.assert_resume_endpoint_key_allowed(
                cleaned,
                expected_key_fp=(rec or {}).get("comfyui_key_fp"),
                environ=key_env,
            )
        except (RuntimeError, ValueError):
            return None
        return cleaned

    if operation == "segment":
        from . import segments as seg_mod
        from .storyboard import read_json_safe
        segment_num = job.get("segment")
        if isinstance(segment_num, bool) or not isinstance(segment_num, int) or segment_num < 1:
            return [], (False if drain_only else default_provider == "comfyui")
        if "_segment_preparation" in job:
            pending = job.get("_segment_preparation") if isinstance(job.get("_segment_preparation"), dict) else {}
        else:
            seg_edit_path = control.safe_inputs_child(out, "segment-edit.json") if out else None
            pending, _ = read_json_safe(seg_edit_path, {}) if seg_edit_path is not None else ({}, bool(out))
        if pending.get("applied"):
            return [], False
        staged, staged_bad = (
            seg_mod._read_staged_segment(out, pending, str(segment_num - 1))
            if out and pending
            else ({}, False)
        )
        if not staged_bad and (seg_mod.staged_clip_ready(pending, staged, out_dir=out)
                               or seg_mod.staged_download_available(out, pending, staged, segment_num)):
            return [], False
        if not staged_bad and staged.get("task") and not staged.get("terminal_failed"):
            if (staged.get("provider") or "runninghub") != "comfyui":
                return [], False
            url = _valid_saved_url(staged)
            return ([url], False) if url else ([], True)
        return [], (not drain_only and not pending.get("generated") and default_provider == "comfyui")

    if operation != "pipeline":
        return [], False
    from .storyboard import read_json_safe
    state_file = control.safe_output_child(out, "state.json") if out else None
    state, _ = read_json_safe(state_file, {}) if state_file is not None else ({}, bool(out))
    if job["kind"] == "one":
        if state.get("task") and not state.get("terminal_failed") and not (
            drain_only and out and film.video_download_recorded(state) and has_local_clip(out, "clip.mp4")
        ):
            if (state.get("provider") or "runninghub") != "comfyui":
                return [], False
            url = _valid_saved_url(state)
            return ([url], False) if url else ([], True)
        if drain_only:
            return [], False
        if state.get("submission_unknown") and not state.get("task"):
            return [], (state.get("provider") or default_provider) == "comfyui"
        return [], default_provider == "comfyui"

    from h3ref.i18n import use_lang
    saved_urls = []
    needs_pool = False
    with use_lang(job.get("lang")):
        segments = plan_film(job["film"]["shots"], enforce_limit=not drain_only)
        raw_segs = state.get("segs")
        safe_segs = {k: v for k, v in raw_segs.items() if isinstance(v, dict)} if isinstance(raw_segs, dict) else {}
        base_records = dict(job["_reconciled_segs"]) if "_reconciled_segs" in job else dict(safe_segs)
        records = dict(base_records)
        invalidated = set()
        if not drain_only and not job.get("reset_applied"):
            invalidated_map = film.invalidated_segment_records(records, job["frames"], job.get("redo"), job_dir=out)
            invalidated = {int(idx) for idx in invalidated_map}
            records = {**records, **invalidated_map}
        has_blocker = any(
            not (s["idx"] not in invalidated and film.segment_download_complete(out, s["idx"], records.get(str(s["idx"]))))
            and (
                (records.get(str(s["idx"])) or {}).get("terminal_failed")
                or ((records.get(str(s["idx"])) or {}).get("submission_unknown") and not (records.get(str(s["idx"])) or {}).get("task"))
                or (records.get(str(s["idx"])) or {}).get("attempt_blocked")
            )
            for s in segments
        )
        blocked_needs_comfy = False
        inflight_any = False
        for segment in segments:
            rec = records.get(str(segment["idx"]), {})
            clip_done = segment["idx"] not in invalidated and film.segment_download_complete(out, segment["idx"], rec)
            if clip_done:
                continue
            if rec.get("task") and not rec.get("terminal_failed"):
                inflight_any = True
                if (rec.get("provider") or "runninghub") == "comfyui":
                    url = _valid_saved_url(rec)
                    if url:
                        saved_urls.append(url)
                    else:
                        needs_pool = True
            elif drain_only:
                continue
            elif rec.get("terminal_failed") or (rec.get("submission_unknown") and not rec.get("task")):
                fallback_prov = rec.get("provider") or ("runninghub" if rec.get("task") else default_provider)
                if fallback_prov == "comfyui":
                    blocked_needs_comfy = True
            elif not has_blocker and default_provider == "comfyui":
                needs_pool = True
        if not drain_only and blocked_needs_comfy and not (has_blocker and inflight_any):
            needs_pool = True
    if not drain_only and job.get("redo") and not job.get("reset_applied") and not has_blocker and default_provider == "comfyui":
        needs_pool = True
    return list(dict.fromkeys(saved_urls)), needs_pool


def has_alternate_drain_work(job, video_providers, env):
    if not job.get("drain_only"):
        return False
    if any(provider != "comfyui" and not video_provider_missing_keys(provider, env) for provider in video_providers):
        return True
    if (job.get("kind") != "film" or job.get("operation", "pipeline") != "pipeline" or not job.get("output_dir")):
        return False
    from h3ref.i18n import use_lang
    from .jobs import unsettled_tasks
    from .storyboard import read_json_safe

    out = Path(job["output_dir"])
    state_path = control.safe_output_child(out, "state.json")
    state, _ = read_json_safe(state_path, {}) if state_path is not None else ({}, True)
    records = state.get("segs")
    with use_lang(job.get("lang")):
        script = job["film"]
        planned = plan_film(script["shots"], enforce_limit=False)
        if isinstance(records, dict) and any(
            film.segment_local_tail_pending(out, seg["idx"], records.get(str(seg["idx"]))) for seg in planned
        ):
            return True
        planned_frame_keys = {
            f"s{segment['idx'] + 1}-{picture['shot'] + 1}"
            for segment in planned
            for picture in film.refs(script, segment, job["frames"])
            if picture["kind"] == "frame"
        }
        records = state.get("frames")
        if isinstance(records, dict):
            for key in planned_frame_keys:
                cached = records.get(key)
                if isinstance(cached, dict) and _local_batch_frame_ready(out, key, cached):
                    return True
        if not env.get("APIMART_API_KEY", "").strip():
            return False
    tasks, _ = unsettled_tasks(job["output_dir"], "film")
    return any(
        task["kind"] == "frame" and task["state"] == "task_pending" and task["key_or_number"] in planned_frame_keys
        for task in tasks
    )


def _local_batch_frame_ready(out, key, cached):
    return (frames.task_pending(cached) and not cached.get("file") and out is not None
            and film._published_frame(out / "frames" / f"{key}.png"))


def preflight(job, env):
    if job.get("operation") in ("segment", "assemble", "rewrite_segment", "rewrite_prompts"):
        from .segments import preflight as segment_preflight
        segment_preflight(job, env)
        return
    if job["demo"]:
        return
    import shutil
    from h3ref.rewrite import is_rewritten, strip_h3_wrappers
    drain_only = bool(job.get("drain_only"))
    required = []
    local_tail_ready = False
    local_frame_ready = False
    from .storyboard import read_json_safe
    out = Path(job["output_dir"]) if job.get("output_dir") else None
    state_file = control.safe_output_child(out, "state.json") if out else None
    state, _ = read_json_safe(state_file, {}) if state_file is not None else ({}, bool(out))
    operation = job.get("operation", "pipeline")
    needs_rewrite, needs_frames, needs_vision, needs_composition = False, False, False, False
    video_providers = needed_video_providers(job, env)
    if job["kind"] == "one":
        h3 = state.get("h3") or (strip_h3_wrappers(job["prompt"]) if is_rewritten(job["prompt"]) else "")
        needs_rewrite = (not h3) and not drain_only
        needs_vision = not drain_only and config.SUBTITLE_CHECKS_ENABLED and (job.get("check", False) or any(ord(ch) > 0x2E80 for ch in h3))
    else:
        from h3ref.i18n import use_lang
        raw_frames = state.get("frames")
        safe_frames = {k: v for k, v in raw_frames.items() if isinstance(v, dict)} if isinstance(raw_frames, dict) else {}
        raw_segs = state.get("segs")
        safe_segs = {k: v for k, v in raw_segs.items() if isinstance(v, dict)} if isinstance(raw_segs, dict) else {}
        with use_lang(job.get("lang")):
            segments = plan_film(job["film"]["shots"], enforce_limit=not drain_only)
            compositions = film.saved_compositions(safe_frames, reference_versions=film.frame_reference_versions(job["film"], segments, safe_frames))
            records = dict(job["_reconciled_segs"]) if "_reconciled_segs" in job else dict(safe_segs)
            invalidated = set()
            if operation == "pipeline" and not drain_only and not job.get("reset_applied"):
                invalidated_map = film.invalidated_segment_records(records, job["frames"], job.get("redo"), job_dir=out)
                invalidated = {int(idx) for idx in invalidated_map}
                records = {**records, **invalidated_map}
            has_blocker = operation == "pipeline" and any(
                not (s["idx"] not in invalidated and film.segment_download_complete(out, s["idx"], records.get(str(s["idx"]))))
                and (
                    (records.get(str(s["idx"])) or {}).get("terminal_failed")
                    or ((records.get(str(s["idx"])) or {}).get("submission_unknown") and not (records.get(str(s["idx"])) or {}).get("task"))
                    or (records.get(str(s["idx"])) or {}).get("attempt_blocked")
                )
                for s in segments
            )
            if drain_only and operation == "pipeline":
                local_tail_ready = any(
                    film.segment_local_tail_pending(out, s["idx"], records.get(str(s["idx"]))) for s in segments
                )
            for segment in segments:
                pics = film.refs(job["film"], segment, job["frames"])
                if operation != "frame":
                    for p in pics:
                        if p["kind"] == "frame":
                            fkey = f"s{segment['idx'] + 1}-{p['shot'] + 1}"
                            fcached = safe_frames.get(fkey) or {}
                            if drain_only:
                                local_ready = _local_batch_frame_ready(out, fkey, fcached)
                                local_frame_ready |= local_ready
                                needs_frames |= frames.task_pending(fcached) and not local_ready
                            else:
                                needs_frames |= (not out or not (out / "frames" / f"{fkey}.png").exists() or frames.task_pending(fcached))
                if not drain_only and operation != "frame" and job.get("optimize_storyboard", True):
                    for picture in pics:
                        if picture["kind"] != "frame":
                            continue
                        key = f"s{segment['idx'] + 1}-{picture['shot'] + 1}"
                        cached = safe_frames.get(key) or {}
                        needs_composition |= (not out or not (out / "frames" / f"{key}.png").exists()) and not any(
                            cached.get(field) for field in ("prompt", "composition", "task", "error", "moderation_error", "submission_unknown"))
                if not drain_only and operation == "pipeline":
                    rec = records.get(str(segment["idx"]), {})
                    if not isinstance(rec, dict):
                        rec = {}
                    raw_override = rec.get("prompt_override")
                    override_fmt = raw_override.get("format") if isinstance(raw_override, dict) else None
                    if not has_blocker and not film.frozen_segment(rec) and override_fmt != "h3":
                        paths = film.picture_paths(out, segment, pics) if out is not None else []
                        tail_invalidated = any(p["kind"] == "prev" and (segment["idx"] - 1) in invalidated for p in pics)
                        reference = film.reference_version(paths) if (out is not None and not tail_invalidated and all(p.is_file() for p in paths)) else None
                        _, cached = film.segment_resume_prompt(rec, job["film"], segment, pics, len(segments), compositions, reference)
                        needs_rewrite |= not cached
        if operation == "frame":
            frame_downloaded = False
            if drain_only and out is not None:
                fe_path = control.safe_inputs_child(out, "frame-edit.json")
                fe_doc, fe_bad = read_json_safe(fe_path, {}) if fe_path is not None else ({}, True)
                if not fe_bad and fe_doc and not fe_doc.get("applied"):
                    revision = fe_doc.get("revision")
                    frame_downloaded = bool(fe_doc.get("downloaded")) or (
                        control.valid_revision(revision)
                        and bool(fe_doc.get("task"))
                        and film._published_frame(out / "inputs" / f"frame-{revision}.png")
                    )
            if not frame_downloaded:
                needs_frames = True
        # film.stage_check catches missing vision configuration and records it,
        # so the UI must not turn that optional check into a blocking key requirement.
    video_ready = False
    for provider in video_providers:
        check_env = env
        if provider == "comfyui":
            saved_urls, needs_pool = resumable_comfyui_state(job, env)
            if drain_only:
                check_env = config.drain_video_env(env)
                urls = list(saved_urls)
                if needs_pool or not urls:
                    urls.extend(config.video_settings(check_env)["comfyui_urls"][:1])
                if urls:
                    endpoint_requirements = [
                        video_provider_missing_keys(provider, config.drain_video_env(check_env, comfyui_urls=[url]))
                        for url in dict.fromkeys(urls)
                    ]
                    if any(not missing for missing in endpoint_requirements):
                        video_ready = True
                    else:
                        required.extend(key for missing in endpoint_requirements for key in missing)
                    continue
            elif saved_urls:
                if not needs_pool:
                    check_env = {**env, "COMFYUI_URL": config.format_endpoint_urls(saved_urls)}
                elif env.get("COMFYUI_URL", "").strip():
                    try:
                        parsed_urls = config.parse_endpoint_urls(env["COMFYUI_URL"], "COMFYUI_URL")
                    except ValueError:
                        invalid("COMFYUI_URL", "[URL]", "choice")
                    merged_urls = list(dict.fromkeys([*parsed_urls, *saved_urls])) if parsed_urls else []
                    check_env = {**env, "COMFYUI_URL": config.format_endpoint_urls(merged_urls)}
        missing = video_provider_missing_keys(provider, check_env)
        video_ready |= not missing
        required.extend(missing)
    if needs_rewrite or needs_composition:
        names = config.llm_settings(env)["key_names"]
        if not any(env.get(name, "").strip() for name in names):
            required.append(" / ".join(names))
    if needs_frames and not env.get("APIMART_API_KEY", "").strip():
        required.append("APIMART_API_KEY")
    if needs_vision and not (env.get("VISION_API_KEY", "").strip() or env.get("APIMART_API_KEY", "").strip()):
        required.append("VISION_API_KEY / APIMART_API_KEY")
    frames_ready = needs_frames and bool(env.get("APIMART_API_KEY", "").strip())
    if required and not (drain_only and (video_ready or frames_ready or local_tail_ready or local_frame_ready)):
        raise InputError("keys", names=", ".join(dict.fromkeys(required)))
    single_clip_retrieve = drain_only and job["kind"] != "film"
    if operation == "pipeline" and (not shutil.which("ffprobe") or (not single_clip_retrieve and not shutil.which("ffmpeg"))):
        raise InputError("ffmpeg")
