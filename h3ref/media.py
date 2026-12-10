"""ffmpeg helpers: picture shrinking, last frames, sample frames, joining clips."""
import math
import os
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path

from . import control
from .i18n import message


def ff(*args):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args]
    proc = subprocess.Popen(cmd, stderr=subprocess.PIPE, bufsize=0)
    tail = bytearray()
    tail_lock = threading.Lock()
    process_exited = threading.Event()
    stop_reader = threading.Event()

    def drain_stderr():
        with proc.stderr as stderr:
            try:
                try:
                    fd = stderr.fileno()
                except OSError:
                    fd = None  # In-memory streams have no pipe to configure.
                if fd is not None:
                    if os.name == "nt":
                        from _winapi import PeekNamedPipe
                        from msvcrt import get_osfhandle

                        handle = get_osfhandle(fd)
                    else:
                        os.set_blocking(fd, False)
                while not stop_reader.is_set():
                    exited = process_exited.is_set()
                    if fd is not None and os.name == "nt":
                        available, _ = PeekNamedPipe(handle)
                        chunk = stderr.read(min(8192, available)) if available else None
                    else:
                        chunk = stderr.read(8192)
                    if chunk is None:
                        # An inherited writer can keep the pipe open after FFmpeg exits.
                        if exited:
                            break
                        process_exited.wait(0.02)
                        continue
                    if not chunk:
                        break
                    with tail_lock:
                        overflow = len(tail) + len(chunk) - 65536
                        if overflow > 0:
                            del tail[:overflow]
                        tail.extend(chunk)
            except (OSError, ValueError):
                pass

    reader = threading.Thread(target=drain_stderr, daemon=True)
    timed_out = False
    try:
        reader.start()
        try:
            rc = proc.wait(timeout=900)
        except subprocess.TimeoutExpired:
            timed_out = True
    finally:
        if timed_out or proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
        process_exited.set()
        if reader.ident is None:
            proc.stderr.close()
        else:
            reader.join(timeout=5)
            stop_reader.set()
    with tail_lock:
        stderr_bytes = bytes(tail)
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, 900, stderr=stderr_bytes)
    if rc:
        if stderr_bytes:
            print(stderr_bytes.decode("utf-8", errors="replace"), file=sys.stderr, end="")
        raise subprocess.CalledProcessError(rc, cmd, stderr=stderr_bytes)


def duration(path: Path, *, require_video: bool = False) -> float:
    options = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 60}

    def probe(*args):
        result = subprocess.run(["ffprobe", "-v", "error", *args, "-of", "csv=p=0", str(path)], **options)
        if result.returncode:
            detail = (result.stderr or "").strip().lower()
            if detail.endswith(("invalid data found when processing input", "invalid data found",
                                "moov atom not found", ": end of file")) or detail == "end of file":
                return ""
            raise subprocess.CalledProcessError(result.returncode, result.args, stderr=result.stderr)
        return result.stdout.strip()

    if require_video:
        if not probe("-select_streams", "V:0", "-show_entries", "stream=index"):
            return 0.0
    out = probe("-show_entries", "format=duration")
    if out in ("", "N/A"):
        out = probe("-select_streams", "v:0", "-show_entries", "stream=duration")
    try:
        seconds = float(out or 0)
    except ValueError:
        return 0.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def shrink(src: Path, out: Path, longest: int = 1024) -> Path:
    """Image models bill reference pictures by their pixels (a 5 MB picture pushed a 1K frame from $0.015 to $0.023);
    1024 px on the long side looks the same to them."""
    from PIL import Image
    with Image.open(src) as im:
        im = im.convert("RGB")
        im.thumbnail((longest, longest), Image.LANCZOS)
        im.save(out, "JPEG", quality=90)
    return out


def _tail_file_version(out: Path) -> tuple[int, int] | None:
    try:
        fd, st = control.open_safe_regular_file(out.parent, out.name)
    except FileNotFoundError:
        return None
    os.close(fd)
    return st.st_mtime_ns, st.st_size


def last_frame(video: Path, out: Path) -> Path:
    video = Path(video)
    control.safe_child_exists(video.parent, video.name)
    out = Path(out)
    if control._has_symlink_ancestor(out.parent):
        raise OSError(f"Refusing unsafe output directory: {out.parent}")
    out.parent.mkdir(parents=True, exist_ok=True)
    control.safe_child_exists(out.parent, f".{out.name}.tmp.jpg")
    before_stat = _tail_file_version(out)
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.", dir=out.parent) as tmp_dir:
        tmp = Path(tmp_dir) / "frame.jpg"
        # Give the JPEG encoder a full-range format even when the seek yields no frames.
        jpeg_options = ("-pix_fmt", "yuvj420p", "-update", "1", "-q:v", "2", str(tmp))
        for offset in ("-0.15", "-0.5", "-1.0", "-2.0"):
            tmp.unlink(missing_ok=True)
            ff("-sseof", offset, "-i", str(video), "-frames:v", "1", *jpeg_options)
            if control.has_nonempty_regular_file(tmp.parent, tmp.name):
                control.atomic_copy_regular_file(tmp.parent, tmp.name, out)
                return out
            after_stat = _tail_file_version(out)
            if after_stat is not None and after_stat[1] > 0 and after_stat != before_stat:
                return out
        # Container-relative seeks can all land past the end of the video stream.
        # Decode the video and overwrite one staged image until the last frame.
        tmp.unlink(missing_ok=True)
        ff("-i", str(video), "-map", "0:V:0", *jpeg_options)
        if control.has_nonempty_regular_file(tmp.parent, tmp.name):
            control.atomic_copy_regular_file(tmp.parent, tmp.name, out)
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


_JOIN_MARKER = ".h3ref-join-tmp"
_JOIN_SIGNATURE = b"h3ref-media-join-v1\n"
_JOIN_FILES = frozenset((_JOIN_MARKER, "joined.mp4"))


def _remove_join_staging(entry: Path) -> None:
    """Remove a marked staging directory containing only files created by join."""
    try:
        info = entry.lstat()
        if not stat.S_ISDIR(info.st_mode) or control.stat_is_reparse_or_symlink(info) or control._has_symlink_ancestor(entry):
            return
        with ExitStack() as opened:
            parent_fd = entry_fd = None
            location = entry
            if (control._supports_posix_dir_fd_ops() and os.listdir in os.supports_fd
                    and os.rmdir in os.supports_dir_fd):
                parent_fd = control._open_safe_dir_fd(entry.parent)
                opened.callback(os.close, parent_fd)
                entry_fd = control._open_traversal_fd(entry.name, dir_fd=parent_fd, readable=True)
                opened.callback(os.close, entry_fd)
                location = entry.name
                if not os.path.samestat(info, os.fstat(entry_fd)):
                    return
                names = os.listdir(entry_fd)
                marker = _JOIN_MARKER
            else:
                names = os.listdir(entry)
                marker = entry / _JOIN_MARKER
            if _JOIN_MARKER not in names or not _JOIN_FILES.issuperset(names):
                return
            children = {}
            for name in names:
                child = name if entry_fd is not None else entry / name
                child_info = os.lstat(child, dir_fd=entry_fd)
                if not stat.S_ISREG(child_info.st_mode) or control.stat_is_reparse_or_symlink(child_info):
                    return
                children[name] = child_info
            if entry_fd is None:
                marker_fd, marker_info = control.open_safe_regular_file(entry, _JOIN_MARKER)
            else:
                marker_fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=entry_fd)
                marker_info = None
            with os.fdopen(marker_fd, "rb") as signature:
                marker_info = marker_info if marker_info is not None else os.fstat(signature.fileno())
                if (not stat.S_ISREG(marker_info.st_mode)
                        or not os.path.samestat(marker_info, children[_JOIN_MARKER])
                        or signature.read(len(_JOIN_SIGNATURE) + 1) != _JOIN_SIGNATURE):
                    return
            if not os.path.samestat(info, os.lstat(location, dir_fd=parent_fd)):
                return
            for name in sorted(names, key=lambda name: name == _JOIN_MARKER):
                child = name if entry_fd is not None else entry / name
                if not os.path.samestat(children[name], os.lstat(child, dir_fd=entry_fd)):
                    return
                if entry_fd is None:
                    control.safe_unlink_child(entry, name)
                else:
                    os.unlink(child, dir_fd=entry_fd)
            if ((parent_fd is not None or not control._has_symlink_ancestor(entry))
                    and os.path.samestat(info, os.lstat(location, dir_fd=parent_fd))):
                os.rmdir(location, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        print("[WARN]", message("film_assembly_cleanup_failed", path=entry, detail=exc), file=sys.stderr)


def join(paths: list[Path], out: Path, *, cleanup_stale: bool = False, stale_prefix: str | None = None):
    """Clips one after another at the first clip's size, 24 fps, stereo 48 kHz (silence for a clip without sound)."""
    control.safe_child_exists(out.parent, out.name)
    control.safe_child_exists(out.parent, f".{out.name}.tmp.mp4")
    for path in paths:
        control.safe_child_exists(path.parent, path.name)
    wh = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                         str(paths[0])], check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60).stdout.strip().split(",")
    w, h = int(wh[0]), int(wh[1])
    if w <= 0 or h <= 0:
        raise ValueError(message("media_invalid_video_dimensions", width=w, height=h, path=paths[0]))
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
    prefix = f".{out.name}.h3join."
    if cleanup_stale:
        try:
            for entry in out.parent.iterdir():
                if (entry.name.startswith(prefix) if stale_prefix is None
                    else entry.name.startswith(stale_prefix) and ".mp4.h3join." in entry.name):
                    _remove_join_staging(entry)
        except OSError as exc:
            print("[WARN]", message("film_assembly_cleanup_failed", path=out.parent, detail=exc), file=sys.stderr)
    tmp_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=out.parent))
    try:
        with (tmp_dir / _JOIN_MARKER).open("xb") as marker:
            marker.write(_JOIN_SIGNATURE)
    except BaseException:
        try:
            control.safe_unlink_child(tmp_dir, _JOIN_MARKER)
            tmp_dir.rmdir()
        except OSError:
            pass
        raise
    try:
        tmp = tmp_dir / "joined.mp4"
        ff(*args, "-filter_complex", ";".join(chains), "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-crf", "18", "-preset", "fast",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(tmp))
        control.publish_staged_regular_file(tmp, out)
    finally:
        _remove_join_staging(tmp_dir)
