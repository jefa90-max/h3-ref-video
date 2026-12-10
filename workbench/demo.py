"""Offline artifacts only. This module never calls a model or cloud API."""
import hashlib
import json
import shutil
import subprocess
import sys
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageDraw

from h3ref import control, film, media, rewrite
from h3ref.i18n import use_lang
from .i18n import InputError, message


def demo_h3_prompt(n_images: int, seconds: float, aspect: str, number: int) -> str:
    refs_desc = ", ".join(f"<Subject {i}> from <Picture {i}>" for i in range(1, n_images + 1)) or "<Subject 1> Demo character"
    retention = "; ".join(f"<Subject {i}>: fully_preserved" for i in range(1, max(1, n_images) + 1)) + "."
    parts = {
        "subject_definitions": f"{refs_desc} (DEMO offline preview for segment {number}).",
        "summary": f"[reference generation] Offline demo H3 preview for segment {number} ({seconds:g}s, {aspect}).",
        "retention_analysis": retention,
        "detailed_description": (
            f"Demo offline {aspect} clip ({seconds:g}s).\n"
            f"[Shot 1] Offline preview of segment {number}; configure API keys and disable demo mode for real LLM rewriting."
        ),
        "overall_soundscape": "Natural ambient room tone and subtle movement foley.",
        "non_diegetic_music": "N/A",
    }
    return "\n\n".join(f"{name}:\n{parts[name]}" for name in rewrite.SECTIONS)


def _ensure_directory(directory: Path) -> None:
    if control._has_symlink_ancestor(directory):
        raise OSError(f"Unsafe demo directory: {directory}")
    if not directory.exists():
        if directory.parent == directory:
            raise OSError(f"Missing demo root directory: {directory}")
        _ensure_directory(directory.parent)
        control.safe_mkdir_child(directory.parent, directory.name)
    elif not directory.is_dir():
        raise OSError(f"Unsafe demo directory: {directory}")


@contextmanager
def _staged_file(target: Path, staging_dir: Path | None = None):
    _ensure_directory(target.parent)
    control.safe_child_exists(target.parent, target.name)
    stage_root = Path(staging_dir) if staging_dir is not None else target.parent
    _ensure_directory(stage_root)
    with tempfile.TemporaryDirectory(prefix=".demo-", dir=stage_root) as temporary:
        staged = Path(temporary) / target.name
        yield staged
        control.publish_staged_regular_file(staged, target)


def placeholder(path, label, aspect, *, staging_dir: Path | None = None):
    path = Path(path)
    size = {"9:16": (270, 480), "16:9": (480, 270), "1:1": (360, 360)}[aspect]
    image = Image.new("RGB", size, "#103c3c")
    draw = ImageDraw.Draw(image)
    draw.rectangle((16, 16, size[0] - 16, size[1] - 16), outline="#74c9ad", width=2)
    draw.text((32, size[1] // 2 - 20), "DEMO / OFFLINE", fill="white")
    draw.text((32, size[1] // 2 + 6), label, fill="#74c9ad")
    with _staged_file(path, staging_dir=staging_dir) as staged:
        image.save(staged)
    return path


def render_clip(output, seconds, aspect, label):
    output = Path(output)
    _ensure_directory(output.parent)
    control.safe_child_exists(output.parent, output.name)
    still = placeholder(output.with_suffix(".png"), label, aspect)
    _render_still(still, output, seconds)


def _render_still(still, output, seconds, *, staging_dir=None):
    control.safe_child_exists(still.parent, still.name)
    with _staged_file(output, staging_dir=staging_dir) as staged:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", str(still),
             "-t", str(seconds), "-r", "24", "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(staged)],
            check=True, timeout=120,
        )


def run(request):
    out = Path(request["output_dir"])
    staging_dir = out / "inputs" / ".staging"
    _ensure_directory(staging_dir)
    lang = request["lang"]
    log = lambda key, **values: print(message(key, lang, **values), flush=True)
    log("demo_start")
    mode = request.get("frames", "none")
    frames_count = 0
    if request["kind"] == "film":
        script = request["film"]
        demo_cast_map: dict[str, str] = {}
        for index, person in enumerate(script.get("cast", [])):
            orig_pic = str(person.get("picture") or "")
            if not Path(orig_pic).is_file():
                if orig_pic not in demo_cast_map:
                    demo_cast_map[orig_pic] = str(placeholder(out / "inputs" / f"demo-cast-{index}.png", f"CAST {index + 1}", script["aspect"], staging_dir=staging_dir))
                person["picture"] = demo_cast_map[orig_pic]
        if script.get("board") and not Path(script["board"]).is_file():
            script["board"] = str(placeholder(out / "inputs" / "demo-board.png", "BOARD", script["aspect"], staging_dir=staging_dir))
        source = out / "inputs" / "demo-film.json"
        control.atomic_write_bytes_safe(source, json.dumps(script, ensure_ascii=False, indent=2).encode("utf-8"))
        with use_lang(lang):
            film.log_created_preflight(film.Job(out), out / "inputs" / "film.json")
        from .storyboard import load_film_safe
        try:
            script = load_film_safe(out, source.name, normalized_times=True)
        except (OSError, SystemExit, ValueError, film.FilmValidationError) as exc:
            raise InputError("film_invalid", detail=str(exc)) from exc
        segments = film.plan(script["shots"])
        aspect = script["aspect"]
        for segment in segments:
            pics = film.refs(script, segment, mode)
            prompt = film.compile_prompt(script, segment, pics, len(segments))
            control.safe_mkdir_child(out, "prompts")
            control.atomic_write_text_safe(out / "prompts" / f"seg{segment['idx'] + 1}.zh.txt", prompt)
            for picture in pics:
                if picture["kind"] == "frame":
                    name = f"s{segment['idx'] + 1}-{picture['shot'] + 1}"
                    path = out / "frames" / f"{name}.png"
                    if not control.safe_child_exists(path.parent, path.name):
                        control.check_pause(out)
                        placeholder(path, name, aspect, staging_dir=staging_dir)
                    frames_count += 1
                    log("demo_frame", name=name)
    else:
        aspect = request["aspect"]
        segments = [{"idx": 0, "seconds": request["seconds"]}]
    log("demo_plan", segments=len(segments), frames=frames_count)
    control.atomic_write_json_safe(out / "plan.json", segments)
    if request["kind"] == "film":
        from .storyboard import frame_records, plan
        from .jobs import _validate_json_payload_size, write_json
        records = frame_records(request, strict=True)
        for description in plan(request)[3]:
            records.setdefault(description["key"], {"prompt": description["prompt"], "file": description["path"], "cny": 0})
        demo_payload = {"frames": records}
        _validate_json_payload_size(demo_payload, field="request", max_bytes=control.SAFE_JSON_MAX_BYTES)
        write_json(out / "inputs" / "demo-frames.json", demo_payload)
    if request.get("operation") == "frames":
        log("frames_ready")
        return
    has_video = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if has_video:
        clips = []
        for segment in segments:
            control.check_pause(out)
            name = f"seg{segment['idx'] + 1}"
            digest = hashlib.sha256()
            frame_dir = out / "frames"
            try:
                names = control.safe_list_children(frame_dir)
            except FileNotFoundError:
                names = []
            prefix = f"s{segment['idx'] + 1}-"
            for filename in sorted(name for name in names if name.startswith(prefix) and name.endswith(".png")):
                fd, _ = control.open_safe_regular_file(frame_dir, filename)
                with os.fdopen(fd, "rb") as frame:
                    for chunk in iter(lambda: frame.read(256 * 1024), b""):
                        digest.update(chunk)
            revision = digest.hexdigest()[:6]
            still = placeholder(out / "inputs" / f"demo-{name}.png", f"{name} / {revision}", aspect, staging_dir=staging_dir)
            clip = out / "clips" / f"{name}.mp4"
            _render_still(still, clip, segment["seconds"], staging_dir=staging_dir)
            tail_target = clip.with_name(f"{name}-last.jpg")
            with _staged_file(tail_target, staging_dir=staging_dir) as staged_tail:
                media.last_frame(clip, staged_tail)
            clips.append(clip)
            log("demo_clip", name=name)
        control.check_pause(out)
        final = out / ("film.mp4" if request["kind"] == "film" else "clip.mp4")
        if request["kind"] == "film" and control.safe_child_exists(out, "state.json"):
            fjob = film.Job(out)
            changed_demo = False
            for segment in segments:
                srec = fjob.state.get("segs", {}).get(str(segment["idx"]))
                if isinstance(srec, dict) and ("manual_rewrite" in srec or "clip_prompts" in srec):
                    srec.pop("manual_rewrite", None)
                    srec.pop("clip_prompts", None)
                    changed_demo = True
            if changed_demo:
                fjob.save()
        if len(clips) == 1:
            control.atomic_copy_regular_file(clips[0].parent, clips[0].name, final)
        else:
            media.join(clips, final)
    else:
        log("demo_no_video")
    report = message("demo_report", lang, kind=request["kind"], mode=mode, segments=len(segments), frames=frames_count,
                     seconds=sum(s["seconds"] for s in segments), path=out,
                     video=message("demo_video" if has_video else "demo_no_video", lang))
    if request["kind"] == "film":
        with use_lang(lang):
            notes = film.preflight_report_lines(film.Job(out), script)
        if notes:
            report = report.rstrip() + "\n\n" + "\n".join(notes)
    control.atomic_write_text_safe(out / "report.md", report)
    log("demo_done", path=out / "report.md")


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
