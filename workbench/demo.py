"""Offline artifacts only. This module never calls a model or cloud API."""
import hashlib
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from PIL import Image, ImageDraw

from h3ref import config, control, film, media, rewrite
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


def _staged_file(target: Path, staging_dir: Path | None = None) -> Path:
    target = Path(target)
    suffix = target.suffix or ".bin"
    if staging_dir is not None:
        stage_root = Path(staging_dir)
        stage_root.mkdir(parents=True, exist_ok=True)
        return stage_root / f"{target.stem}-{uuid.uuid4().hex[:8]}{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target.with_name(f".{target.stem}-{uuid.uuid4().hex[:8]}{suffix}")


def placeholder(path, label, aspect, *, staging_dir: Path | None = None):
    path = Path(path)
    size = {"9:16": (270, 480), "16:9": (480, 270), "1:1": (360, 360)}[aspect]
    image = Image.new("RGB", size, "#103c3c")
    draw = ImageDraw.Draw(image)
    draw.rectangle((16, 16, size[0] - 16, size[1] - 16), outline="#74c9ad", width=2)
    draw.text((32, size[1] // 2 - 20), "DEMO / OFFLINE", fill="white")
    draw.text((32, size[1] // 2 + 6), label, fill="#74c9ad")
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = _staged_file(path, staging_dir=staging_dir)
    try:
        image.save(staged)
        config.atomic_replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    return path


def render_clip(output, seconds, aspect, label, *, staging_dir: Path | None = None):
    output = Path(output)
    still_target = (staging_dir / f"{output.stem}-{uuid.uuid4().hex[:8]}.png") if staging_dir is not None else output.with_suffix(".png")
    still = placeholder(still_target, label, aspect, staging_dir=staging_dir)
    output.parent.mkdir(parents=True, exist_ok=True)
    staged = _staged_file(output, staging_dir=staging_dir)
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", str(still),
             "-t", str(seconds), "-r", "24", "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(staged)],
            check=True, timeout=120,
        )
        config.atomic_replace(staged, output)
    finally:
        staged.unlink(missing_ok=True)
        if staging_dir is not None:
            still.unlink(missing_ok=True)


def run(request):
    out = Path(request["output_dir"])
    staging_dir = out / "inputs" / ".staging"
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
        source.write_text(json.dumps(script, ensure_ascii=False, indent=2), encoding="utf-8")
        with use_lang(lang):
            film.log_created_preflight(film.Job(out), out / "inputs" / "film.json")
        try:
            script = film.load(source, normalized_times=True)
        except (SystemExit, film.FilmValidationError) as exc:
            raise InputError("film_invalid", detail=str(exc)) from exc
        segments = film.plan(script["shots"])
        aspect = script["aspect"]
        for segment in segments:
            pics = film.refs(script, segment, mode)
            prompt = film.compile_prompt(script, segment, pics, len(segments))
            (out / "prompts").mkdir(exist_ok=True)
            (out / "prompts" / f"seg{segment['idx'] + 1}.zh.txt").write_text(prompt, encoding="utf-8")
            for picture in pics:
                if picture["kind"] == "frame":
                    name = f"s{segment['idx'] + 1}-{picture['shot'] + 1}"
                    path = out / "frames" / f"{name}.png"
                    if not path.exists():
                        control.check_pause(out)
                        placeholder(path, name, aspect, staging_dir=staging_dir)
                    frames_count += 1
                    log("demo_frame", name=name)
    else:
        aspect = request["aspect"]
        segments = [{"idx": 0, "seconds": request["seconds"]}]
    log("demo_plan", segments=len(segments), frames=frames_count)
    (out / "plan.json").write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")
    if request["kind"] == "film":
        from .storyboard import frame_records, plan
        from .jobs import write_json
        records = frame_records(request)
        for description in plan(request)[3]:
            records.setdefault(description["key"], {"prompt": description["prompt"], "file": description["path"], "cny": 0})
        write_json(out / "inputs" / "demo-frames.json", {"frames": records})
    if request.get("operation") == "frames":
        log("frames_ready")
        return
    has_video = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if has_video:
        clips = []
        for segment in segments:
            control.check_pause(out)
            name = f"seg{segment['idx'] + 1}"
            frame_paths = sorted(p for p in (out / "frames").glob(f"s{segment['idx'] + 1}-*.png") if not p.name.startswith("."))
            revision = hashlib.sha256(b"".join(p.read_bytes() for p in frame_paths)).hexdigest()[:6]
            still = placeholder(out / "inputs" / f"demo-{name}.png", f"{name} / {revision}", aspect, staging_dir=staging_dir)
            clip = out / "clips" / f"{name}.mp4"
            clip.parent.mkdir(exist_ok=True)
            staged_clip = _staged_file(clip, staging_dir=staging_dir)
            try:
                subprocess.run(
                    ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", str(still),
                     "-t", str(segment["seconds"]), "-r", "24", "-c:v", "libx264", "-preset", "ultrafast",
                     "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(staged_clip)],
                    check=True, timeout=120,
                )
                config.atomic_replace(staged_clip, clip)
            finally:
                staged_clip.unlink(missing_ok=True)
            tail_target = clip.with_name(f"{name}-last.jpg")
            staged_tail = _staged_file(tail_target, staging_dir=staging_dir)
            try:
                media.last_frame(clip, staged_tail)
                config.atomic_replace(staged_tail, tail_target)
            finally:
                staged_tail.unlink(missing_ok=True)
            clips.append(clip)
            log("demo_clip", name=name)
        control.check_pause(out)
        final = out / ("film.mp4" if request["kind"] == "film" else "clip.mp4")
        if request["kind"] == "film" and (out / "state.json").is_file():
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
            staged_final = _staged_file(final, staging_dir=staging_dir)
            try:
                shutil.copyfile(clips[0], staged_final)
                config.atomic_replace(staged_final, final)
            finally:
                staged_final.unlink(missing_ok=True)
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
    staged_report = _staged_file(out / "report.md", staging_dir=staging_dir)
    try:
        staged_report.write_text(report, encoding="utf-8")
        config.atomic_replace(staged_report, out / "report.md")
    finally:
        staged_report.unlink(missing_ok=True)
    log("demo_done", path=out / "report.md")


if __name__ == "__main__":
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    try:
        run(request)
    except control.JobPaused as exc:
        control.emit_paused_diagnostic(exc, job_dir=Path(request["output_dir"]), lang=request.get("lang"))
        raise SystemExit(control.EXIT_CODE_PAUSED) from exc
