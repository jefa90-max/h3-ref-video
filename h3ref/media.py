"""ffmpeg helpers: picture shrinking, last frames, sample frames, joining clips."""
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from . import control
from .i18n import message


def ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True, timeout=900)


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout.strip()
    try:
        return float(out or 0)
    except ValueError:
        return 0.0


def shrink(src: Path, out: Path, longest: int = 1024) -> Path:
    """Image models bill reference pictures by their pixels (a 5 MB picture pushed a 1K frame from $0.015 to $0.023);
    1024 px on the long side looks the same to them."""
    from PIL import Image
    with Image.open(src) as im:
        im = im.convert("RGB")
        im.thumbnail((longest, longest), Image.LANCZOS)
        im.save(out, "JPEG", quality=90)
    return out


def last_frame(video: Path, out: Path) -> Path:
    video = Path(video)
    control.safe_child_exists(video.parent, video.name)
    out = Path(out)
    if control._has_symlink_ancestor(out.parent):
        raise OSError(f"Refusing unsafe output directory: {out.parent}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out_exists = control.safe_child_exists(out.parent, out.name)
    control.safe_child_exists(out.parent, f".{out.name}.tmp.jpg")
    before_stat = None
    if out_exists:
        st = out.stat()
        before_stat = (st.st_mtime_ns, st.st_size)
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.", dir=out.parent) as tmp_dir:
        tmp = Path(tmp_dir) / "frame.jpg"
        for offset in ("-0.15", "-0.5", "-1.0", "-2.0"):
            tmp.unlink(missing_ok=True)
            ff("-sseof", offset, "-i", str(video), "-frames:v", "1", "-update", "1", "-q:v", "2", str(tmp))
            if control.has_nonempty_regular_file(tmp.parent, tmp.name):
                control.atomic_copy_regular_file(tmp.parent, tmp.name, out)
                return out
            if control.has_nonempty_regular_file(out.parent, out.name):
                st = out.stat()
                if before_stat is None or (st.st_mtime_ns, st.st_size) != before_stat:
                    return out
    raise RuntimeError(f"last_frame failed to extract a frame from {video}")


def sample_frames(video: Path, out_dir: Path, n: int = 8, width: int = 480) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    d = duration(video)
    paths = []
    for k in range(n):
        p = out_dir / f"f{k}.jpg"
        ff("-ss", f"{d * (k + 0.5) / n:.2f}", "-i", str(video), "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "3", str(p))
        if p.exists():
            paths.append(p)
    return paths


def has_audio(path: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout.strip()
    return bool(out)


def join(paths: list[Path], out: Path, *, cleanup_stale: bool = False):
    """Clips one after another at the first clip's size, 24 fps, stereo 48 kHz (silence for a clip without sound)."""
    control.safe_child_exists(out.parent, out.name)
    control.safe_child_exists(out.parent, f".{out.name}.tmp.mp4")
    for path in paths:
        control.safe_child_exists(path.parent, path.name)
    if cleanup_stale:
        try:
            for entry in out.parent.iterdir():
                if not entry.name.startswith(f".{out.name}."):
                    continue
                try:
                    info = entry.lstat()
                    is_reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    if stat.S_ISDIR(info.st_mode) and not is_reparse and not control._has_symlink_ancestor(entry):
                        shutil.rmtree(entry)
                except OSError as exc:
                    print("[WARN]", message("film_assembly_cleanup_failed", path=entry, detail=exc), file=sys.stderr)
        except OSError as exc:
            print("[WARN]", message("film_assembly_cleanup_failed", path=out.parent, detail=exc), file=sys.stderr)
    wh = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                         str(paths[0])], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout.strip().split(",")
    w, h = int(wh[0]), int(wh[1])
    args, chains = [], []
    for p in paths:
        args += ["-i", str(p)]
    for k, p in enumerate(paths):
        chains.append(f"[{k}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p[v{k}]")
        if has_audio(p):
            chains.append(f"[{k}:a]aformat=sample_rates=48000:channel_layouts=stereo[a{k}]")
        else:
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{duration(p):.3f}[a{k}]")
    chains.append("".join(f"[v{k}][a{k}]" for k in range(len(paths))) + f"concat=n={len(paths)}:v=1:a=1[v][a]")
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.", dir=out.parent) as tmp_dir:
        tmp = Path(tmp_dir) / "joined.mp4"
        ff(*args, "-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-crf", "18", "-preset", "fast",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(tmp))
        control.publish_staged_regular_file(tmp, out)
