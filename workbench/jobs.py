"""Persist task metadata and run the existing CLI in an isolated child process."""
import atexit
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from h3ref import comfy, config, control, film, frames
from h3ref.preflight import FilmValidationError, inspect_automatic
from .i18n import MESSAGES, InputError, message
from .inputs import film_refs, preflight, validate
from .directories import create_output_directory

EXIT_CODE_PAUSED = control.EXIT_CODE_PAUSED
ACTIVE_STATUSES = ("queued", "running", "pausing", "stopping")
RESUMABLE_STATUSES = ("failed", "interrupted", "paused", "stopped")
SETTLED_STATUSES = ("succeeded", "failed", "interrupted", "paused", "stopped")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SUMMARY_CACHE_TTL_SEC = 10.0
_INTERNAL_REQUEST_KEYS = (
    "redo", "reset_applied", "reset_skipped_segments", "resume_frame_tasks", "drain_only", "drain_no_assemble",
    "_restore_operation", "_reconciled_segs", "_segment_preparation",
)

ARTIFACT_TYPES = {".mp4": "video", ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
                  ".md": "report", ".txt": "file", ".json": "file"}
SECRET_NAMES = ("RUNNINGHUB_API_KEY", "COMFYUI_API_KEY", "APIMART_API_KEY", "LLM_API_KEY", "GEMINI_API_KEY",
                "VISION_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NGROK_AUTHTOKEN")


class OperationMismatchError(InputError):
    def __init__(self, expected_operation_id, current_operation_id, current_status):
        super().__init__(
            "job_operation_mismatch",
            expected_operation_id=expected_operation_id,
            current_operation_id=current_operation_id or "",
            current_status=current_status,
        )
        self.expected_operation_id = expected_operation_id
        self.current_operation_id = current_operation_id
        self.current_status = current_status


class JobControlStateError(InputError):
    def __init__(self, key="job_not_active", **values):
        super().__init__(key, **values)


class ControlWriteError(RuntimeError):
    pass


class DeleteBlockedError(InputError):
    def __init__(self, *, job_id, status, blocking_items, state_unreadable=False):
        super().__init__(
            "job_delete_unsettled_tasks",
            count=len(blocking_items) if blocking_items else 1,
        )
        self.job_id = job_id
        self.status = status
        self.blocking_items = blocking_items
        self.state_unreadable = state_unreadable


class DeleteIOError(RuntimeError):
    def __init__(self, path, detail, *, side_effects="none"):
        super().__init__(detail)
        self.path = str(path)
        self.detail = str(detail)
        self.side_effects = side_effects


class JobLogUnsafeError(InputError):
    def __init__(self):
        super().__init__("job_log_unsafe")


class RunOutcome:
    __slots__ = (
        "id", "status", "operation_id", "error", "cleanup_failed",
        "has_unsettled_tasks", "state_unreadable", "has_submission_unknown",
    )

    def __init__(
        self,
        identifier,
        status,
        operation_id,
        error=None,
        cleanup_failed=False,
        *,
        has_unsettled_tasks=False,
        state_unreadable=False,
        has_submission_unknown=False,
    ):
        self.id = identifier
        self.status = status
        self.operation_id = operation_id
        self.error = error
        self.cleanup_failed = bool(cleanup_failed)
        self.has_unsettled_tasks = bool(has_unsettled_tasks)
        self.state_unreadable = bool(state_unreadable)
        self.has_submission_unknown = bool(has_submission_unknown)

    def to_payload(self):
        return {
            "id": self.id,
            "status": self.status,
            "operation_id": self.operation_id,
            "error": self.error,
            "cleanup_failed": self.cleanup_failed,
            "has_unsettled_tasks": self.has_unsettled_tasks,
            "state_unreadable": self.state_unreadable,
            "has_submission_unknown": self.has_submission_unknown,
        }


class RunState:
    def __init__(self, operation_id: str):
        self.operation_id = operation_id
        self.event = threading.Event()
        self.cleanup_failed = False
        self.cleanup_error: str | None = None
        self.stop_started = False
        self.outcome: RunOutcome | None = None


SUBMISSION_STOP_GRACE_MAX_SECONDS = 120.0
SUBMISSION_STOP_GRACE_SECONDS = 30.0
SUBMISSION_STOP_GRACE_ASYNC_SECONDS = SUBMISSION_STOP_GRACE_SECONDS


def _edit_json_max_bytes() -> int:
    limit = control.SAFE_JSON_MAX_BYTES
    return max(1, limit - min(65536, limit // 16))


def _single_frame_prompt_max_bytes() -> int:
    # Frame records can persist both prompt and failed_prompt (2x), and a subsequent
    # frame-edit.json embeds previous (2x) plus the new prompt (1x) = 3x. Bounding a
    # single prompt to 1/4 of the edit cap prevents follow-up & moderation-recovery lockouts.
    return max(1, _edit_json_max_bytes() // 4)


def _validate_projected_frame_storage_size(out: Path, prompt: str, *, demo: bool) -> None:
    prompt_bytes = len(json.dumps(prompt, ensure_ascii=False).encode("utf-8"))
    single_cap = _single_frame_prompt_max_bytes()
    if prompt_bytes > single_cap:
        raise InputError(
            "invalid",
            field="prompt",
            value=str(prompt_bytes),
            reason="number",
            low=0,
            high=single_cap,
        )
    # Moderation failure (save_frame_failure) stores failed_prompt alongside existing prompt,
    # so worst-case growth on top of the current file is prompt_bytes + metadata overhead.
    delta = prompt_bytes + 4096
    if demo:
        target = control.safe_inputs_child(out, "demo-frames.json")
        cur_bytes = target.stat().st_size if target is not None and target.is_file() else 0
        budget = _edit_json_max_bytes()
    else:
        target = control.safe_output_child(out, "state.json")
        cur_bytes = target.stat().st_size if target is not None and target.is_file() else 0
        state_cap = control.effective_state_json_max_bytes()
        budget = max(1, state_cap - min(65536, state_cap // 16))
    projected = cur_bytes + delta
    if projected > budget:
        raise InputError(
            "invalid",
            field="prompt",
            value=str(projected),
            reason="number",
            low=0,
            high=budget,
        )


def _missing_expected_state_file(
    out_dir: Path,
    record: dict,
    *,
    require_operation_files: bool = False,
    require_staged_for_active_edit: bool = False,
) -> str | None:
    """Return the path of a missing expected state/pending file when prior state is known, else None."""
    safe_st = control.safe_output_child(out_dir, "state.json")
    safe_fe = control.safe_inputs_child(out_dir, "frame-edit.json")
    safe_se = control.safe_inputs_child(out_dir, "segment-edit.json")
    if safe_st is None or not safe_st.exists():
        return str(out_dir / "state.json")
    check_ops = bool(require_operation_files or record.get("has_unsettled_tasks"))
    if check_ops and record.get("operation") == "frame" and (safe_fe is None or not safe_fe.exists()):
        return str(out_dir / "inputs" / "frame-edit.json")
    if check_ops and record.get("operation") == "segment" and (safe_se is None or not safe_se.exists()):
        return str(out_dir / "inputs" / "segment-edit.json")
    if (check_ops or require_staged_for_active_edit) and safe_se is not None and safe_se.exists():
        seg_edit, se_bad = _safe_read_json_dict(safe_se)
        if se_bad:
            return str(out_dir / "inputs" / "segment-edit.json")
        if seg_edit and not seg_edit.get("applied"):
            strict_staged = bool(
                record.get("operation") == "segment"
                or record.get("has_unsettled_tasks")
                or record.get("state_unreadable")
                or not seg_edit.get("error")
            )
            if strict_staged:
                rev = seg_edit.get("revision")
                staged_p = control.safe_staged_state_path(out_dir, rev)
                if staged_p is None or not staged_p.exists():
                    return str(out_dir / "inputs" / f"segment-{rev}" / "state.json")
    return None


def _validate_json_payload_size(
    payload: dict,
    *,
    field: str,
    max_bytes: int | None = None,
) -> bytes:
    """Ensure a persisted JSON object does not exceed its reader byte budget."""
    if max_bytes is None:
        max_bytes = control.SAFE_JSON_MAX_BYTES
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    if len(encoded) > max_bytes:
        raise InputError(
            "invalid",
            field=field,
            value=str(len(encoded)),
            reason="number",
            low=0,
            high=max_bytes,
        )
    return encoded


def _validate_request_json_size(request: dict, *, reserve_headroom: bool = False) -> None:
    """Ensure persisted inputs/request.json and projected state/demo-frames stay within reader byte budgets."""
    req_cap = _edit_json_max_bytes() if reserve_headroom else control.SAFE_JSON_MAX_BYTES
    encoded = _validate_json_payload_size(request, field="request", max_bytes=req_cap)
    if request.get("drain_only"):
        return
    if request.get("kind") == "film" and isinstance(request.get("film"), dict):
        film_doc = request["film"]
        shots = film_doc.get("shots") if isinstance(film_doc.get("shots"), list) else []
        if shots:
            shared_bytes = (
                sum(
                    len(json.dumps(str(film_doc.get(k) or ""), ensure_ascii=False).encode("utf-8"))
                    for k in ("look", "style", "setting", "speech")
                )
                + sum(
                    len(json.dumps(c, ensure_ascii=False).encode("utf-8"))
                    for c in (film_doc.get("cast") or [])
                    if isinstance(c, dict)
                )
            )
            shots_bytes = sum(len(json.dumps(s, ensure_ascii=False).encode("utf-8")) for s in shots)
            num_shots = len(shots)
            try:
                from h3ref import film as film_mod
                num_segs = len(film_mod.plan(shots, enforce_limit=False))
            except (Exception, SystemExit):
                num_segs = num_shots
            projected_state_bytes = len(encoded) + num_segs * (3 * shared_bytes + 8192) + 3 * shots_bytes
            if request.get("frames") != "none":
                projected_state_bytes += num_shots * (2 * shared_bytes + 4096) + 2 * shots_bytes
            state_cap = control.effective_state_json_max_bytes()
            if projected_state_bytes > state_cap:
                raise InputError(
                    "invalid",
                    field="request",
                    value=str(projected_state_bytes),
                    reason="number",
                    low=0,
                    high=state_cap,
                )
            if request.get("demo") and request.get("frames") != "none":
                # Demo storyboard persists frames into inputs/demo-frames.json, read under SAFE_JSON_MAX_BYTES (10 MiB).
                # Each shot prompt embeds shared look/cast descriptions plus shot text and boilerplate.
                projected_demo_frames_bytes = num_shots * (shared_bytes + 2048) + shots_bytes + 4096
                demo_cap = _edit_json_max_bytes()
                if projected_demo_frames_bytes > demo_cap:
                    raise InputError(
                        "invalid",
                        field="request",
                        value=str(projected_demo_frames_bytes),
                        reason="number",
                        low=0,
                        high=demo_cap,
                    )


def write_json(path, value):
    control.atomic_write_json_safe(path, value)


def command(request, root):
    out = Path(request["output_dir"])
    if request["kind"] == "film" and request.get("operation") in ("segment", "assemble", "rewrite_segment", "rewrite_prompts"):
        return [sys.executable, "-u", "-m", "workbench.segments", str(out / "inputs" / "request.json")]
    if request["kind"] == "film" and (request.get("operation", "pipeline") != "pipeline" or request.get("redo") or request.get("drain_only")):
        return [sys.executable, "-u", "-m", "workbench.storyboard", str(out / "inputs" / "request.json")]
    if request["demo"]:
        return [sys.executable, "-u", "-m", "workbench.demo", str(out / "inputs" / "request.json")]
    argv = [sys.executable, "-u", str(root / "h3ref.py"), request["kind"]]
    if request["kind"] == "one":
        argv += ["--prompt", str(out / "inputs" / "prompt.txt"), "--seconds", str(request["seconds"]),
                 "--aspect", request["aspect"], "--out", str(out)]
        for path in request["images"]:
            argv += ["--image", path]
        if request.get("seed") is not None:
            argv += ["--seed", str(request["seed"])]
        if request.get("check"):
            argv += ["--check"]
    else:
        argv += [str(out), "--film", str(out / "inputs" / "film.json"), "--frames", request["frames"]]
        if not request.get("optimize_storyboard", True):
            argv.append("--no-optimize-storyboard")
    return argv


def _linux_stat_fields(pid) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rparen = raw.rfind(")")
    return raw[rparen + 2:].split() if rparen >= 0 else []


def _linux_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


_DEFAULT_OS_KILL = os.kill


def _darwin_bsdinfo(pid):
    import ctypes

    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    # PROC_PIDTBSDINFO returns the 136-byte struct proc_bsdinfo.
    buf = ctypes.create_string_buffer(136)
    ctypes.set_errno(0)
    size = lib.proc_pidinfo(pid, 3, 0, buf, len(buf))
    return (buf.raw if size == len(buf) else None), (ctypes.get_errno() if size == 0 else 0)


def _darwin_kernel_start_time(pid=None):
    import ctypes
    import struct

    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    # Both kern.boottime and the leading field of kinfo_proc use LP64 timeval.
    buf = ctypes.create_string_buffer(16 if pid is None else 648)
    size = ctypes.c_size_t(len(buf))
    if pid is None:
        read = lib.sysctlbyname
        read.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                         ctypes.c_void_p, ctypes.c_size_t]
        args = (b"kern.boottime",)
    else:
        read = lib.sysctl
        read.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        args = ((ctypes.c_int * 4)(1, 14, 1, pid), 4)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    read.restype = ctypes.c_int
    if read(*args, buf, ctypes.byref(size), None, 0) == 0 and size.value == len(buf):
        return struct.unpack_from("=qi", buf)
    return 0, 0


def _valid_pid(pid):
    return type(pid) is int and 0 < pid <= (0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF)


def process_alive(pid):
    if not _valid_pid(pid):
        return False
    if os.name == "nt":
        from .processes import windows_process_alive

        return windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        pass
    else:
        if sys.platform == "darwin" and os.kill is _DEFAULT_OS_KILL:
            import struct

            try:
                info, error = _darwin_bsdinfo(pid)
            except (OSError, AttributeError):
                return True
            return error != errno.ESRCH and (info is None or struct.unpack_from("=I", info, 4)[0] != 5)
    if sys.platform.startswith("linux"):
        return _linux_stat_fields(pid)[:1] not in (["Z"], ["X"])
    return True


def _linux_pgid_only_zombies(pgid: int, *, proc_root: Path | None = None) -> bool:
    """Return True on Linux when every process in process group `pgid` is a zombie/dead entry."""
    root = Path("/proc") if proc_root is None else proc_root
    if proc_root is None and (not sys.platform.startswith("linux") or not root.is_dir()):
        return False
    try:
        entries = list(root.iterdir())
    except OSError:
        return False
    found_member = False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        except OSError:
            return False
        rparen = raw.rfind(")")
        if rparen == -1:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 3:
            continue
        try:
            entry_pgrp = int(fields[2])
        except ValueError:
            continue
        if entry_pgrp == pgid:
            found_member = True
            if fields[0] not in ("Z", "X"):
                return False
    return found_member


def _darwin_pgid_only_zombies_or_exiting(pgid: int) -> bool:
    if sys.platform != "darwin" or pgid <= 0:
        return False
    import ctypes
    import struct

    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_listpgrppids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        members = (ctypes.c_int * 1024)()
        ctypes.set_errno(0)
        count = lib.proc_listpgrppids(pgid, members, ctypes.sizeof(members))
        if not 0 <= count < len(members) or (count == 0 and ctypes.get_errno() not in (0, errno.ESRCH)):
            return False
        uid = os.geteuid()
        # sys/proc_info.h: PROC_PIDTBSDINFO returns struct proc_bsdinfo (136 bytes).
        # Its first six uint32_t fields end with pbi_uid. PROC_FLAG_INEXIT is 4.
        info = ctypes.create_string_buffer(136)
        for member in members[:count]:
            ctypes.set_errno(0)
            size = lib.proc_pidinfo(member, 3, 0, info, len(info))
            if size == 0 and ctypes.get_errno() == errno.ESRCH:
                continue  # XNU lists zombie PIDs but doesn't return their BSD info.
            if size != len(info):
                return False
            flags, status, _, pid, _, member_uid = struct.unpack_from("=6I", info)
            if pid != member or member_uid != uid or (status != 5 and not flags & 4):
                return False
        return True
    except (AttributeError, OSError):
        return False


def _signal_posix_group(pgid, sig, *, reap_leader=None):
    try:
        os.killpg(pgid, sig)
    except PermissionError as denied:
        if sys.platform != "darwin":
            raise
        if reap_leader is not None:
            reap_leader()
        deadline = time.monotonic() + 0.25
        while True:
            try:
                os.killpg(pgid, sig)
                return
            except PermissionError:
                if not _darwin_pgid_only_zombies_or_exiting(pgid):
                    raise denied
                if time.monotonic() >= deadline:
                    raise ProcessLookupError(errno.ESRCH, f"Process group {pgid} has exited") from denied
                time.sleep(0.01)


def _posix_group_alive(pid):
    if os.name == "nt":
        return False
    if not _valid_pid(pid) or pid <= 1:
        return False
    getpgrp = getattr(os, "getpgrp", None)
    own_pgrp = getpgrp() if callable(getpgrp) else None
    if own_pgrp is not None and pid == own_pgrp:
        return False
    killpg = getattr(os, "killpg", None)
    if not callable(killpg):
        return process_alive(pid)
    try:
        killpg(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return not _darwin_pgid_only_zombies_or_exiting(pid)
    if _linux_pgid_only_zombies(pid):
        return False
    return True


def _dirty_affected_segments(saved, out, total_segs):
    from .storyboard import review_state
    dirty = review_state(out).get("dirty_segments", [])
    if not dirty:
        return set()
    if saved.get("frames") == "shot":
        return {int(d) for d in dirty}
    return {num for num in range(1, total_segs + 1) if any(num >= int(d) for d in dirty)}


def _video_env_signature(env):
    try:
        vcfg = config.video_settings(env)
        provider = vcfg["provider"]
        urls = tuple(vcfg["comfyui_urls"])
    except ValueError:
        provider = (env.get("VIDEO_PROVIDER") or "").strip().lower()
        urls = ((env.get("COMFYUI_URL") or "").strip(), (env.get("COMFYUI_URLS") or "").strip())
    return (
        provider,
        urls,
        (env.get("COMFYUI_API_KEY") or "").strip(),
        (env.get("RUNNINGHUB_API_KEY") or "").strip(),
    )


_DEFAULT_SUBPROCESS_POPEN = subprocess.Popen


def capture_process_identity(pid) -> str | None:
    """Capture a platform process creation-time identity token to detect OS PID reuse after restarts."""
    if not _valid_pid(pid):
        return None
    if os.name == "nt":
        from .processes import windows_process_create_time

        return windows_process_create_time(pid)
    if sys.platform.startswith("linux") or Path(f"/proc/{pid}/stat").is_file():
        fields = _linux_stat_fields(pid)
        if len(fields) < 20 or fields[0] in ("Z", "X"):
            return None
        boot_id = _linux_boot_id()
        return f"linux:{boot_id}:{fields[19]}" if boot_id else f"linux:{fields[19]}"
    if sys.platform == "darwin":
        try:
            import struct
            info, error = _darwin_bsdinfo(pid)
            if info is not None:
                sec, usec = struct.unpack_from("=QQ", info, 120)
            elif error == errno.EPERM:
                sec, usec = _darwin_kernel_start_time(pid)
            else:
                return None
            if sec or usec:
                return f"darwin:{sec}:{usec}"
        except (OSError, AttributeError, ValueError):
            pass
        return None
    if subprocess.Popen is not _DEFAULT_SUBPROCESS_POPEN:
        return None
    try:
        res = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1.0,
        )
        if res.returncode == 0:
            stamp = " ".join(res.stdout.strip().split())
            if stamp:
                return f"posix:{stamp}"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _pid_reused(pid, expected_identity) -> bool:
    """Return True when current process identity or boot time disproves the recorded identity."""
    if not expected_identity or not isinstance(expected_identity, str) or expected_identity == "inaccessible":
        return False
    if not _valid_pid(pid) or pid == os.getpid():
        return False
    identity_parts = expected_identity.split(":")
    actual = None
    checked_alive = False
    if os.name != "nt" and len(identity_parts) == 3:
        platform_name, boot_or_start, start_or_usec = identity_parts
        if sys.platform.startswith("linux") and platform_name == "linux" and boot_or_start:
            current_boot = _linux_boot_id()
            if current_boot and current_boot != boot_or_start:
                return True
        elif (sys.platform == "darwin" and platform_name == "darwin"
              and re.fullmatch(r"[0-9]{1,20}", boot_or_start) and re.fullmatch(r"[0-9]{1,6}", start_or_usec)):
            checked_alive = True
            actual = capture_process_identity(pid) if process_alive(pid) else None
            if actual is not None:
                return actual != "inaccessible" and actual != expected_identity
            try:
                boot_sec, _ = _darwin_kernel_start_time()
            except (OSError, AttributeError):
                boot_sec = 0
            if boot_sec > 0 and int(boot_or_start) + 60 < boot_sec:
                return True
    if not checked_alive:
        actual = capture_process_identity(pid) if process_alive(pid) else None
    if os.name == "nt" and actual == "inaccessible" and re.fullmatch(r"win:[0-9]{1,20}", expected_identity):
        from .processes import windows_boot_filetime

        try:
            return int(expected_identity[4:]) + 60 * 10_000_000 < windows_boot_filetime()
        except OSError:
            return False
    if actual is None or actual == "inaccessible":
        return False
    return actual != expected_identity


def _pid_identity_matches(pid, expected_identity) -> bool:
    """Return True ONLY when pid is alive and its current creation identity explicitly matches expected_identity."""
    if not expected_identity or not isinstance(expected_identity, str) or expected_identity == "inaccessible":
        return False
    if not _valid_pid(pid) or pid <= 1 or pid == os.getpid():
        return False
    if not process_alive(pid):
        return False
    actual = capture_process_identity(pid)
    if actual is None or actual == "inaccessible":
        return False
    return actual == expected_identity


def _linux_group_has_lock_fd(pgid: int, lock_identity: tuple[int, int]) -> bool:
    expected_pgrp = str(pgid).encode("ascii")
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            raw = (proc / "stat").read_bytes()
            _, separator, fields = raw.rpartition(b") ")
            parts = fields.split()
            if not separator or len(parts) < 3 or parts[0] in (b"Z", b"X") or parts[2] != expected_pgrp:
                continue
            for fd_path in (proc / "fd").iterdir():
                try:
                    st = fd_path.stat()
                except FileNotFoundError:
                    continue
                if (st.st_dev, st.st_ino) == lock_identity and os.getpgid(int(proc.name)) == pgid:
                    return True
        except OSError:
            continue  # A process can exit or belong to another user.
    return False


def _darwin_group_has_lock_fd(pgid: int, lock_identity: tuple[int, int]) -> bool:
    import ctypes
    import struct

    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.proc_listpgrppids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    proc_pidlistfds, prox_fdtype_vnode, proc_pidfdvnodepathinfo = 1, 1, 2
    members = (ctypes.c_int * 1024)()
    count = lib.proc_listpgrppids(pgid, members, ctypes.sizeof(members))
    if not 0 < count <= len(members):
        return False
    descriptors = ctypes.create_string_buffer(8 * 4096)  # struct proc_fdinfo
    vnode = ctypes.create_string_buffer(1200)  # struct vnode_fdinfowithpath
    for member in members[:count]:
        size = lib.proc_pidinfo(member, proc_pidlistfds, 0, descriptors, len(descriptors))
        if not 0 < size <= len(descriptors) or size % 8:
            continue
        for fd, fd_type in struct.iter_unpack("=iI", descriptors.raw[:size]):
            if fd_type != prox_fdtype_vnode:
                continue
            size_read = lib.proc_pidfdinfo(member, fd, proc_pidfdvnodepathinfo, vnode, len(vnode))
            if size_read != len(vnode):
                continue
            # pvip.vip_vi.vi_stat in <sys/proc_info.h>.
            dev = struct.unpack_from("=I", vnode, 24)[0]
            ino = struct.unpack_from("=Q", vnode, 32)[0]
            if (dev, ino) != lock_identity:
                continue
            try:
                if os.getpgid(member) == pgid:
                    return True
            except OSError:
                continue
    return False


def _verify_posix_lock_group_ownership(out_dir, pid, expected_operation_id=None) -> bool:
    if not out_dir or probe_worker_lock(out_dir) != "held":
        return False
    meta, lock_identity = control.read_posix_worker_lock_meta(out_dir)
    if (
        not isinstance(meta, dict) or lock_identity is None
        or meta.get("source") != "workbench" or meta.get("pgid", meta.get("pid")) != pid
        or (expected_operation_id is not None and meta.get("operation_id") != expected_operation_id)
    ):
        return False
    try:
        if sys.platform.startswith("linux"):
            return _linux_group_has_lock_fd(pid, lock_identity)
        if sys.platform == "darwin":
            return _darwin_group_has_lock_fd(pid, lock_identity)
    except (OSError, AttributeError, ValueError, OverflowError):
        return False
    return False


def _expected_orphan_lock_op(record):
    # A synthetic stop operation ID tracks the request without keying the worker lock.
    if record.get("orphan_lock_unkeyed"):
        return None
    return record.get("operation_id") or None


def _restore_orphan_stop_operation(record, previous_op, prev_unkeyed):
    if previous_op is None:
        record.pop("operation_id", None)
    else:
        record["operation_id"] = previous_op
    if prev_unkeyed:
        record["orphan_lock_unkeyed"] = True
    else:
        record.pop("orphan_lock_unkeyed", None)


def _has_terminable_workbench_orphan(record) -> bool:
    pid = record.get("pid")
    if pid is None:
        return _recoverable_worker_group(record) is not None
    if not _valid_pid(pid) or pid <= 1 or pid == os.getpid():
        return False
    if _pid_identity_matches(pid, record.get("pid_identity")):
        return True
    return (
        os.name != "nt"
        and (not process_alive(pid) or (record.get("pid_identity") is None and _expected_orphan_lock_op(record)))
        and pid != os.getpgrp()
        and _posix_group_alive(pid)
        and _verify_posix_lock_group_ownership(record.get("output_dir"), pid, _expected_orphan_lock_op(record))
    )


def _recoverable_worker_group(record) -> int | None:
    out_dir = record.get("output_dir")
    operation_id = record.get("operation_id")
    if (
        os.name == "nt" or record.get("pid") is not None or record.get("orphan_lock_unkeyed")
        or not isinstance(operation_id, str) or not operation_id or probe_worker_lock(out_dir) != "held"
    ):
        return None
    meta, _ = control.read_posix_worker_lock_meta(out_dir)
    if not isinstance(meta, dict) or meta.get("source") != "workbench" or meta.get("operation_id") != operation_id:
        return None
    pgid = meta.get("pgid", meta.get("pid"))
    if (
        _valid_pid(pgid) and pgid > 1 and pgid != os.getpgrp()
        and _posix_group_alive(pgid) and _verify_posix_lock_group_ownership(out_dir, pgid, operation_id)
    ):
        return pgid
    return None


def _terminate_verified_orphan(pid, expected_identity, out_dir=None, *, expected_operation_id=None) -> None:
    """Terminate only after verifying the leader identity or a descendant's worker lock."""
    if not _valid_pid(pid):
        if out_dir and probe_worker_lock(out_dir) != "unlocked":
            raise TimeoutError(f"Orphan worker lock still held or unreadable for pid={pid}")
        return
    if os.name == "nt":
        from .processes import windows_terminate_verified_pid

        windows_terminate_verified_pid(pid, expected_identity, timeout=5.0)
        if out_dir and probe_worker_lock(out_dir) != "unlocked":
            raise TimeoutError(f"Orphan worker lock still held or unreadable for pid={pid}")
        return

    def _lock_busy() -> bool:
        return bool(out_dir and probe_worker_lock(out_dir) != "unlocked")

    def _wait_for_lock_release() -> None:
        deadline = time.monotonic() + 0.25
        while _lock_busy():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Orphan worker lock still held or unreadable for pid={pid}")
            time.sleep(min(0.05, remaining))

    if pid <= 1 or pid == os.getpid():
        if _lock_busy():
            raise TimeoutError(f"Orphan worker lock still held or unreadable for pid={pid}")
        return
    if _pid_reused(pid, expected_identity):
        if _lock_busy():
            raise TimeoutError(f"Orphan worker lock still held or unreadable after pid={pid} reuse")
        return
    getpgrp = getattr(os, "getpgrp", None)
    own_pgrp = getpgrp() if callable(getpgrp) else None
    can_killpg = bool(callable(getattr(os, "killpg", None)) and (own_pgrp is None or pid != own_pgrp))
    group_verified = False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if _pid_reused(pid, expected_identity):
            if _lock_busy():
                raise TimeoutError(f"Orphan worker lock still held or unreadable after pid={pid} reuse")
            return
        leader_alive = process_alive(pid)
        group_alive = _posix_group_alive(pid)
        if not leader_alive and not group_alive:
            _wait_for_lock_release()
            return
        if leader_alive:
            lock_verified = (
                expected_identity is None and expected_operation_id and group_alive and can_killpg
                and _verify_posix_lock_group_ownership(out_dir, pid, expected_operation_id)
            )
            if not _pid_identity_matches(pid, expected_identity) and not lock_verified:
                if process_alive(pid):
                    raise PermissionError(f"Refusing to terminate unverified orphan pid={pid}")
                leader_alive = False
                group_alive = _posix_group_alive(pid)
                if not group_alive:
                    _wait_for_lock_release()
                    return
            elif group_alive:
                group_verified = True
        if not leader_alive:
            if not (can_killpg and (group_verified or _verify_posix_lock_group_ownership(out_dir, pid, expected_operation_id))):
                raise PermissionError(f"Refusing to terminate unverified orphan pid={pid}")
            group_verified = True
        try:
            if can_killpg and group_alive:
                try:
                    _signal_posix_group(pid, sig)
                except ProcessLookupError:
                    if not process_alive(pid):
                        raise
                    if not _pid_identity_matches(pid, expected_identity):
                        if not process_alive(pid):
                            raise
                        raise PermissionError(f"Refusing to terminate unverified orphan pid={pid}")
                    os.kill(pid, sig)
            else:
                os.kill(pid, sig)
        except ProcessLookupError:
            _wait_for_lock_release()
            return
        deadline = time.monotonic() + (2.0 if sig == signal.SIGTERM else 3.0)
        while time.monotonic() < deadline:
            if not _posix_group_alive(pid) and not process_alive(pid):
                if not _lock_busy():
                    return
            time.sleep(0.05)
    if (not _pid_reused(pid, expected_identity) and (_posix_group_alive(pid) or process_alive(pid))) or _lock_busy():
        raise TimeoutError(f"Orphan worker pid={pid} did not terminate")


def probe_worker_lock(output_dir) -> str:
    """Return 'held', 'unlocked' (missing or free), or 'unreadable'."""
    if not output_dir:
        return "unlocked"
    if os.name == "nt":
        try:
            with control.acquire_windows_worker_lock(output_dir, create=False):
                return "unlocked"
        except FileNotFoundError:
            return "unlocked"
        except BlockingIOError:
            return "held"
        except OSError:
            return "unreadable"
    import fcntl
    try:
        fd = control.open_safe_posix_worker_lock(output_dir, create=False)
    except FileNotFoundError:
        return "unlocked"
    except OSError:
        return "unreadable"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "held"
        control.verify_posix_worker_lock(output_dir, fd)
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        return "unreadable"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return "unlocked"


def worker_locked(output_dir):
    return probe_worker_lock(output_dir) != "unlocked"


_DEFAULT_WORKER_LOCKED = worker_locked


def _probe_output_dir_state(path: Path) -> str:
    """Return 'dir', 'missing', or 'unreadable' without swallowing EACCES/ELOOP/EIO like Path.is_dir()."""
    try:
        if control._has_symlink_ancestor(path) or control.is_reparse_or_symlink(path):
            return "unreadable"
    except OSError:
        return "unreadable"
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    return "dir" if stat.S_ISDIR(st.st_mode) else "missing"


def _acquire_posix_worker_lock(output_dir, *, create=True):
    """Acquire the platform worker lock and return its open handle."""
    if not output_dir:
        return None
    inputs = Path(output_dir) / "inputs"
    inputs_state = _probe_output_dir_state(inputs)
    if inputs_state == "missing":
        return None
    if inputs_state == "unreadable":
        raise OSError(f"Unsafe worker lock directory: {inputs}")
    if os.name == "nt":
        return control.acquire_windows_worker_lock(output_dir, create=True)
    import fcntl
    lock_fd = control.open_safe_posix_worker_lock(output_dir, create=create)
    handle = os.fdopen(lock_fd, "r+b")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        control.verify_posix_worker_lock(output_dir, handle.fileno())
    except BaseException:
        handle.close()
        raise
    return handle


def stop_child(child):
    if os.name == "nt":
        child.windows_job.stop(child)
        return
    # All cleanup callers share this lock, even when the leader already exited.
    lock = vars(child).setdefault("_workbench_group_lock", threading.Lock())
    with lock:
        if vars(child).get("_workbench_group_stopped", False):
            return
        stop_posix_group(child)
        child._workbench_group_stopped = True


def _wait_child_bounded(child, timeout=5):
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"Task process pid={getattr(child, 'pid', None)} has not exited") from exc


def stop_posix_group(child):
    getpgrp = getattr(os, "getpgrp", None)
    own_pgrp = getpgrp() if callable(getpgrp) else None
    pid = getattr(child, "pid", None)
    can_killpg = (
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 1
        and (own_pgrp is None or pid != own_pgrp)
    )
    if not can_killpg:
        try:
            child.terminate()
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            _wait_child_bounded(child, timeout=5)
        return
    try:
        _signal_posix_group(pid, signal.SIGTERM, reap_leader=getattr(child, "poll", None))
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            _signal_posix_group(pid, signal.SIGKILL, reap_leader=getattr(child, "poll", None))
        except ProcessLookupError:
            pass
        _wait_child_bounded(child, timeout=5)
    except ProcessLookupError:
        _wait_child_bounded(child, timeout=5)
        return
    # The group can outlive its leader, including descendants that ignore TERM.
    try:
        _signal_posix_group(pid, signal.SIGKILL, reap_leader=getattr(child, "poll", None))
        deadline = time.monotonic() + 5
        while True:
            _signal_posix_group(pid, 0, reap_leader=getattr(child, "poll", None))
            if _linux_pgid_only_zombies(pid):
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Task process group={pid} has not exited")
            time.sleep(0.01)
    except ProcessLookupError:
        return


def stop_posix_descendants_on_exit(child):
    try:
        child.wait()
        # Descendants can retain stdout after the leader dies; do not wait for EOF.
        stop_child(child)
    except Exception:
        pass


def _safe_finite_float(value) -> tuple[float, bool]:
    if value is None:
        return 0.0, False
    num = frames.finite_nonnegative_number(value)
    return (0.0, True) if num is None else (num, False)


def _safe_nonnegative_int(value) -> tuple[int, bool]:
    if value is None:
        return 0, False
    if type(value) is int and value >= 0:
        return value, False
    if type(value) is float and value >= 0 and value.is_integer():
        return int(value), False
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        try:
            return int(value), False
        except ValueError:
            pass
    return 0, True


def _job_locale(record, request) -> str:
    lang = record.get("lang") or request.get("lang") or "en"
    return lang if isinstance(lang, str) and lang in MESSAGES else "en"


def _record_billing_complete(record, *, has_output: bool | None = None, segment=False) -> bool:
    if not isinstance(record, dict):
        return False
    record = dict(record)
    film.collapse_prior_billing(record, segment=segment, has_output=bool(has_output))
    if record.get("billing_complete", True) is not True:
        return False
    if segment and any(record.get(field) is not None and frames.finite_nonnegative_number(record[field]) is None
                       for field in ("coins", "run_s")):
        return False
    cny = record.get("cny")
    if cny is None:
        if has_output is None:
            has_output = bool(record.get("file") or record.get("downloaded"))
        return not has_output
    return frames.finite_nonnegative_number(cny) is not None


def _probe_nonempty_regular_file(root: Path | str, relative_path: Path | str) -> bool | None:
    try:
        fd, st = control.open_safe_regular_file(root, relative_path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    os.close(fd)
    return st.st_size > 0


def _film_billing_complete(out, frame_records, segment_records, *, demo=False) -> bool:
    for directory, records in (("frames", frame_records), ("clips", segment_records)):
        output_ids = set()
        if not demo:
            try:
                names = control.safe_list_children(out / directory)
            except FileNotFoundError:
                names = []
            except OSError:
                return False
            for name in names:
                if directory == "frames":
                    if name.startswith(".") or not name.endswith(".png"):
                        continue
                    identifier = name[:-4]
                else:
                    match = re.fullmatch(r"seg([1-9][0-9]*)\.mp4", name)
                    if match is None:
                        continue
                    identifier = str(int(match[1]) - 1)
                present = _probe_nonempty_regular_file(out, Path(directory) / name)
                if present is None:
                    return False
                if present:
                    output_ids.add(identifier)
        if not output_ids.issubset(records) or not all(
            _record_billing_complete(rec, has_output=True if identifier in output_ids else None, segment=directory == "clips")
            for identifier, rec in records.items()
        ):
            return False
    return True


def _pending_frame_has_output(out, revision) -> bool | None:
    if revision is None:
        return None
    if not control.valid_revision(revision):
        raise ValueError(f"Invalid frame revision: {revision!r}")
    path = control.safe_inputs_child(out, f"frame-{revision}.png")
    if path is None:
        raise ValueError(f"Unsafe staged frame path for revision {revision!r}")
    try:
        fd, st = control.open_safe_regular_file(out, f"inputs/{path.name}")
    except FileNotFoundError:
        return None
    os.close(fd)
    return True if st.st_size > 0 else None


def _valid_frame_key(key) -> bool:
    return isinstance(key, str) and bool(re.fullmatch(r"s[0-9]+-[0-9]+", key))


def _frame_edit_has_billing(pending) -> bool:
    return (pending.get("cny") is not None or pending.get("billing_complete", True) is not True
            or film.has_prior_billing(pending))


def _frame_edit_blocks_discard(edit) -> bool:
    return bool(edit.get("downloaded") or (edit.get("submission_unknown") and not edit.get("task")))


def _require_discardable_frame_edit(out, pending, error_code):
    if not _valid_frame_key(pending.get("key")) or _frame_edit_blocks_discard(pending):
        raise InputError(error_code)
    try:
        staged = _pending_frame_has_output(out, pending.get("revision"))
    except (ValueError, OSError) as exc:
        raise InputError(error_code) from exc
    if pending.get("task_failed") or pending.get("moderation_error"):
        if (_frame_edit_has_billing(pending)
                and (not pending.get("task") or (film.has_prior_billing(pending)
                     and frames.finite_nonnegative_number(pending.get("cny")) is None))
                and not control.valid_revision(pending.get("revision"))):
            raise InputError(error_code)
    elif staged or _frame_edit_has_billing(pending):
        raise InputError(error_code)


def _pending_edits_billing_complete(out, state) -> bool:
    return _pending_edit_billing(out, state)[0]


def _pending_edit_billing(out, state) -> tuple[bool, float, float, float]:
    """Return completeness and uncommitted frame, clip, and GPU charges."""
    from . import segments

    frame_path = control.safe_inputs_child(out, "frame-edit.json")
    frame_edit, bad = _safe_read_json_dict(frame_path) if frame_path is not None else (None, True)
    complete = not bad
    frame_cny = 0.0
    if frame_edit and not frame_edit.get("applied"):
        frame_edit = dict(frame_edit)
        raw_cny = frames.finite_nonnegative_number(frame_edit.get("cny"))
        revision = frame_edit.get("revision")
        try:
            has_output = _pending_frame_has_output(out, revision)
        except (OSError, ValueError):
            complete = False
        else:
            film.collapse_prior_billing(frame_edit, distinct=True, has_output=bool(has_output))
            complete = _record_billing_complete(frame_edit, has_output=has_output)
            frame_records = state.get("frames")
            frame_name = frame_edit.get("key")
            live = frame_records.get(frame_name) if isinstance(frame_records, dict) and isinstance(frame_name, str) else None
            billed_revision = isinstance(live, dict) and control.valid_revision(revision) and live.get("billed_edit_revision") == revision
            unconfirmed = live.get("unconfirmed_billing") if billed_revision else None
            late_charge = raw_cny is not None and isinstance(unconfirmed, dict) and unconfirmed.get("edit_revision") == revision
            already_counted = isinstance(live, dict) and (
                (revision is not None and live.get("revision") == revision)
                or ((frame_edit.get("task_failed") or frame_edit.get("moderation_error")) and (
                    (frame_edit.get("task") and live.get("billed_task") == frame_edit["task"])
                    or (billed_revision and not late_charge)
                ))
            )
            if not already_counted:
                frame_cny, cost_bad = _safe_finite_float(raw_cny if late_charge else frame_edit.get("cny"))
                complete &= not cost_bad
        complete &= not _safe_finite_float(frame_edit.get("run_s"))[1]

    edit_path = control.safe_inputs_child(out, "segment-edit.json")
    edit, bad = _safe_read_json_dict(edit_path) if edit_path is not None else (None, True)
    if bad or not edit or edit.get("applied"):
        return complete and not bad, frame_cny, 0.0, 0.0
    number = edit.get("number")
    staged_path = control.safe_staged_state_path(out, edit.get("revision"))
    if not segments._valid_segment_number(number) or staged_path is None:
        return False, frame_cny, 0.0, 0.0
    staged, bad = _safe_read_state_json_dict(staged_path)
    if bad:
        return False, frame_cny, 0.0, 0.0
    staged_records = (staged or {}).get("segs")
    clip_present = _probe_nonempty_regular_file(staged_path.parent, f"clips/seg{number}.mp4")
    if clip_present is None:
        return False, frame_cny, 0.0, 0.0
    try:
        live = segments._live_segment_record(state, number)
    except InputError:
        return False, frame_cny, 0.0, 0.0
    if _missing_staged_segment_evidence(staged, edit, live):
        return False, frame_cny, 0.0, 0.0
    if staged is None:
        transferred = _segment_edit_already_accounted(live, edit["revision"])
        unstarted = not (edit.get("generated") or edit.get("publishing") or clip_present or edit.get("error"))
        return complete and (transferred or unstarted), frame_cny, 0.0, 0.0
    if not isinstance(staged_records, dict) or any(not isinstance(rec, dict) for rec in staged_records.values()):
        return False, frame_cny, 0.0, 0.0
    target = str(number - 1)
    staged_records = {identifier: dict(rec) for identifier, rec in staged_records.items()}
    pending = staged_records.get(target, {})
    edit_has_output = bool(segments._staged_publication_pending(edit, pending) or clip_present)
    for identifier, rec in staged_records.items():
        film.collapse_prior_billing(rec, segment=True, has_output=identifier == target and edit_has_output)
    if edit_has_output and target not in staged_records:
        return False, frame_cny, 0.0, 0.0
    already_counted = (live.get("revision") == edit["revision"]
                       or segments.failed_staged_billing_transferred(live, edit, pending))
    complete &= all(
        _record_billing_complete(rec, has_output=True if identifier == target and edit_has_output else None, segment=True)
        for identifier, rec in staged_records.items()
    )
    if already_counted:
        return complete, frame_cny, 0.0, 0.0
    video_cny, _ = _safe_finite_float(pending.get("cny"))
    gpu_seconds, _ = _safe_finite_float(pending.get("run_s"))
    return complete, frame_cny, video_cny, gpu_seconds


def _segment_edit_already_accounted(live, revision):
    return (live.get("revision") == revision or live.get("billed_edit_revision") == revision
            or live.get("unapplied_edit") == {"revision": revision})


def _missing_staged_segment_evidence(staged, edit, live):
    records = staged.get("segs") if staged is not None else {}
    if not isinstance(records, dict):
        return True
    target = str(edit["number"] - 1)
    if target in records or _segment_edit_already_accounted(live, edit["revision"]):
        return False
    attempt = edit.get("attempt_error")
    phase = edit.get("phase")
    return (
        (attempt is not None and (not isinstance(attempt, dict) or attempt.get("task_present")
                                  or attempt.get("side_effects") == "unknown"))
        or (staged is None and phase not in (None, ""))
        or phase in ("generation", "publish")
    )


def _windows_final_path(fd: int) -> Path:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    get_final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    get_final_path.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    size = get_final_path(handle, None, 0, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    path_buffer = ctypes.create_unicode_buffer(size)
    written = get_final_path(handle, path_buffer, size, 0)
    if not written:
        raise ctypes.WinError(ctypes.get_last_error())
    if written >= size:
        raise OSError("Log path changed while resolving the Windows file handle")
    return Path(path_buffer.value)


def _windows_dos_path(path: Path) -> Path:
    name = str(path)
    if name.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + name[8:])
    return Path(name.removeprefix("\\\\?\\"))


def _finalize_finite_sum(total: float, digits: int) -> tuple[float, bool]:
    if not math.isfinite(total):
        return 0.0, True
    return round(total, digits), False


def _safe_read_json_dict(path: Path) -> tuple[dict | None, bool]:
    """Return (parsed_dict_or_None_if_missing, unreadable_flag); fail closed on EACCES/ELOOP/FIFO/oversized/bad UTF-8."""
    return control.safe_read_json(path, require_dict=True)


def _safe_read_state_json_dict(path: Path) -> tuple[dict | None, bool]:
    """Return (parsed_state_dict_or_None_if_missing, unreadable_flag) using SAFE_STATE_JSON_MAX_BYTES."""
    return control.safe_read_state_json(path, require_dict=True)


def _normalize_record_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(os.fspath(control._normalize_platform_root_alias(Path(value)))))


def _output_paths_overlap(first: Path, second: Path) -> bool:
    left = Path(_normalize_record_path(str(first)))
    right = Path(_normalize_record_path(str(second)))
    if sys.platform == "darwin":
        for ancestor in (left, *left.parents):
            try:
                case_sensitive = os.pathconf(ancestor, 11)  # Darwin _PC_CASE_SENSITIVE
            except OSError:
                continue
            if case_sensitive == 0:
                left, right = Path(str(left).casefold()), Path(str(right).casefold())
            break
    return left.is_relative_to(right) or right.is_relative_to(left)


_VALID_FILM_OPERATIONS = (
    "pipeline",
    "frames",
    "frame",
    "segment",
    "assemble",
    "rewrite_segment",
    "rewrite_prompts",
)
_SEGMENT_EDIT_OPERATIONS = ("segment", "assemble", "rewrite_segment", "rewrite_prompts")


def _drain_restore_edit_name(operation):
    if operation == "frame":
        return "frame-edit.json"
    if operation in (*_SEGMENT_EDIT_OPERATIONS, "pipeline"):
        return "segment-edit.json"
    return None


def _read_drain_restore_edit(out_dir, edit_name):
    path = control.safe_inputs_child(out_dir, edit_name)
    return _safe_read_json_dict(path) if path is not None else (None, True)


def _validate_and_pin_request(
    request: dict | None,
    record: dict,
    *,
    check_output_dir: bool = True,
    check_operation: bool = True,
    allow_frame_failure_downgrade: bool = False,
) -> tuple[dict | None, bool]:
    """Validate inputs/request.json identity fields against authoritative record and pin them.

    Returns (pinned_dict_or_None, invalid_flag). When request is None, returns (None, False).
    """
    if request is None:
        return None, False
    if not isinstance(request, dict):
        return None, True
    rec_out = record.get("output_dir")
    rec_kind = record.get("kind")
    if not isinstance(rec_out, str) or not rec_out.strip() or not isinstance(rec_kind, str) or not rec_kind:
        return None, True
    if check_output_dir and "output_dir" in request:
        req_out = request.get("output_dir")
        if not isinstance(req_out, str) or not req_out.strip() or "\x00" in req_out or ".." in Path(req_out).parts:
            return None, True
        try:
            if _normalize_record_path(req_out) != _normalize_record_path(rec_out):
                return None, True
        except OSError:
            return None, True
    if "kind" in request:
        if not isinstance(request.get("kind"), str) or request.get("kind") != rec_kind:
            return None, True
    rec_demo = bool(record.get("demo"))
    if "demo" in request:
        if not isinstance(request.get("demo"), bool) or request.get("demo") is not rec_demo:
            return None, True
    if rec_kind == "one":
        if "operation" in request and request.get("operation") != "pipeline":
            return None, True
        pinned_op = "pipeline"
    else:
        if "operation" in request:
            req_op = request.get("operation")
            if not isinstance(req_op, str) or req_op not in _VALID_FILM_OPERATIONS:
                return None, True
        else:
            req_op = None
        rec_op = record.get("operation")
        if rec_op is not None and (not isinstance(rec_op, str) or rec_op not in _VALID_FILM_OPERATIONS):
            return None, True
        eff_req_op = req_op if req_op is not None else "pipeline"
        if check_operation and rec_op is not None:
            restore_drain_match = (
                request.get("drain_only") is True
                and request.get("_restore_operation") == rec_op
                and _drain_restore_edit_name(rec_op) is not None
                and (eff_req_op == "frames" or (rec_op == "frame" and eff_req_op == "pipeline"))
            )
            frame_failure_downgrade_match = bool(
                allow_frame_failure_downgrade
                and rec_op == "frames"
                and eff_req_op == "pipeline"
                and not request.get("drain_only")
            )
            if eff_req_op != rec_op and not restore_drain_match and not frame_failure_downgrade_match:
                return None, True
            pinned_op = rec_op
        else:
            pinned_op = eff_req_op
    pinned = dict(request)
    pinned["output_dir"] = rec_out
    pinned["kind"] = rec_kind
    pinned["demo"] = rec_demo
    pinned["operation"] = pinned_op
    return pinned, False


def _has_frame_failures_state(out_dir: Path) -> bool:
    safe_st = control.safe_output_child(out_dir, "state.json")
    if safe_st is None:
        return False
    st_doc, st_bad = _safe_read_state_json_dict(safe_st)
    return bool(not st_bad and isinstance(st_doc, dict) and st_doc.get("frame_failures"))


def _allow_frame_failure_downgrade(out_dir: Path, raw: dict, record: dict) -> bool:
    return bool(
        record.get("kind") == "film"
        and record.get("operation") == "frames"
        and (raw.get("operation") is None or raw.get("operation") == "pipeline")
        and not raw.get("drain_only")
        and _has_frame_failures_state(out_dir)
    )


def _load_validated_request(out_dir: Path, record: dict) -> tuple[dict | None, bool]:
    """Safely read <out_dir>/inputs/request.json and validate/pin output_dir, kind, and demo to record."""
    req_path = control.safe_inputs_child(out_dir, "request.json")
    if req_path is None:
        return None, True
    raw, bad = _safe_read_json_dict(req_path)
    if bad:
        return None, True
    if raw is None:
        return None, False
    allow_ff_downgrade = _allow_frame_failure_downgrade(out_dir, raw, record)
    return _validate_and_pin_request(raw, record, allow_frame_failure_downgrade=allow_ff_downgrade)


def _has_safe_one_clip(out: Path) -> bool:
    from . import segments as seg_mod
    return seg_mod.has_local_clip(out, "clip.mp4")


def unsettled_tasks(job_dir: Path | str, kind: str, *, demo=False) -> tuple[list[dict], bool]:
    """Authoritative unsettled-task scan across root state, frames, segments, frame-edit, and staged segment-edit."""
    blocking, unreadable, billing_unreadable = _scan_unsettled_tasks(job_dir, kind, demo=demo)
    return blocking, unreadable or billing_unreadable


def _scan_unsettled_tasks(job_dir: Path | str, kind: str, *, demo=False) -> tuple[list[dict], bool, bool]:
    from h3ref import frames
    from . import segments
    from .storyboard import frame_edit_task_pending

    out = Path(job_dir)
    blocking: list[dict] = []
    unreadable = False
    billing_unreadable = False

    if control._has_symlink_ancestor(out) or control.is_reparse_or_symlink(out):
        return [], True, False

    state_path = control.safe_output_child(out, "state.json")
    if state_path is None:
        state, state_bad = None, True
    else:
        state, state_bad = _safe_read_state_json_dict(state_path)
    if state_bad:
        unreadable = True
    state = state or {}

    def bad_billing(record):
        return any(_safe_finite_float(record.get(field))[1]
                   for field in ("cny", "coins", "run_s", "prior_cny", "prior_run_s", "prior_coins"))

    if kind == "one":
        if control.is_reparse_or_symlink(out / "clip.mp4"):
            unreadable = True
        if state.get("submission_unknown") and not state.get("task"):
            blocking.append({
                "kind": "clip", "key_or_number": 1,
                "provider": state.get("provider") or "runninghub",
                "state": "submission_unknown", "task_id": None, "file": "state.json",
            })
        elif (
            state.get("task")
            and not state.get("terminal_failed")
            and not (_has_safe_one_clip(out) and film.video_download_recorded(state))
        ):
            blocking.append({
                "kind": "clip", "key_or_number": 1,
                "provider": state.get("provider") or "runninghub",
                "state": "task_pending", "task_id": str(state["task"]), "file": "state.json",
            })
        return blocking, unreadable, bad_billing(state)

    raw_frames = state.get("frames")
    if raw_frames is not None and not isinstance(raw_frames, dict):
        unreadable = True
        raw_frames = {}
    for key, rec in (raw_frames or {}).items():
        if not isinstance(rec, dict):
            unreadable = True
            continue
        billing_unreadable |= bad_billing(rec)
        if rec.get("submission_unknown") and not rec.get("task"):
            blocking.append({
                "kind": "frame", "key_or_number": str(key),
                "provider": "apimart", "state": "submission_unknown", "task_id": None, "file": "state.json",
            })
        elif frames.task_pending(rec):
            blocking.append({
                "kind": "frame", "key_or_number": str(key),
                "provider": "apimart", "state": "task_pending", "task_id": str(rec["task"]), "file": "state.json",
            })

    raw_segs = state.get("segs")
    if raw_segs is not None and not isinstance(raw_segs, dict):
        unreadable = True
        raw_segs = {}
    for idx_str, rec in (raw_segs or {}).items():
        if not isinstance(rec, dict):
            unreadable = True
            continue
        billing_unreadable |= bad_billing(rec)
        try:
            num = int(idx_str) + 1
        except (TypeError, ValueError):
            num = idx_str
        if rec.get("submission_unknown") and not rec.get("task"):
            blocking.append({
                "kind": "segment", "key_or_number": num,
                "provider": rec.get("provider") or "runninghub",
                "state": "submission_unknown", "task_id": None, "file": "state.json",
            })
        elif segments.task_unresolved(rec, out_dir=out, clip_path=f"clips/seg{num}.mp4"):
            blocking.append({
                "kind": "segment", "key_or_number": num,
                "provider": rec.get("provider") or "runninghub",
                "state": "task_pending", "task_id": str(rec["task"]), "file": "state.json",
            })

    fe_path = control.safe_inputs_child(out, "frame-edit.json")
    if fe_path is None:
        frame_edit, fe_bad = None, True
    else:
        frame_edit, fe_bad = _safe_read_json_dict(fe_path)
    if fe_bad:
        unreadable = True
    elif frame_edit and not frame_edit.get("applied"):
        billing_unreadable |= bad_billing(frame_edit)
        fkey = str(frame_edit.get("key") or "?")
        try:
            staged_frame = _pending_frame_has_output(out, frame_edit.get("revision"))
        except (OSError, ValueError):
            unreadable = True
            staged_frame = False
        if frame_edit.get("downloaded"):
            blocking.append({
                "kind": "frame_edit", "key_or_number": fkey,
                "provider": "apimart", "state": "downloaded",
                "task_id": str(frame_edit["task"]) if frame_edit.get("task") else None,
                "file": "inputs/frame-edit.json",
            })
        elif frame_edit.get("submission_unknown") and not frame_edit.get("task"):
            blocking.append({
                "kind": "frame_edit", "key_or_number": fkey,
                "provider": "apimart", "state": "submission_unknown",
                "task_id": None, "file": "inputs/frame-edit.json",
            })
        elif frame_edit_task_pending(frame_edit):
            blocking.append({
                "kind": "frame_edit", "key_or_number": fkey,
                "provider": "apimart", "state": "task_pending",
                "task_id": str(frame_edit["task"]), "file": "inputs/frame-edit.json",
            })
        elif (staged_frame or (not demo and _frame_edit_has_billing(frame_edit))) and not (
            frame_edit.get("task_failed") or frame_edit.get("moderation_error")
        ):
            blocking.append({
                "kind": "frame_edit", "key_or_number": fkey,
                "provider": "apimart", "state": "downloaded",
                "task_id": None, "file": "inputs/frame-edit.json",
            })

    se_path = control.safe_inputs_child(out, "segment-edit.json")
    if se_path is None:
        seg_edit, se_bad = None, True
    else:
        seg_edit, se_bad = _safe_read_json_dict(se_path)
    if se_bad:
        unreadable = True
    elif seg_edit and not seg_edit.get("applied"):
        revision = seg_edit.get("revision")
        number = seg_edit.get("number")
        staged_path = control.safe_staged_state_path(out, revision)
        valid_num = isinstance(number, int) and not isinstance(number, bool) and number >= 1
        if staged_path is None or not valid_num:
            unreadable = True
        else:
            staged_rel = f"inputs/segment-{revision}/state.json"
            staged_state, staged_bad = _safe_read_state_json_dict(staged_path)
            try:
                live = segments._live_segment_record(state, number)
            except InputError:
                live = {}
                unreadable = True
            if staged_bad or _missing_staged_segment_evidence(staged_state, seg_edit, live):
                unreadable = True
            raw_staged_segs = staged_state.get("segs") if staged_state is not None else None
            if raw_staged_segs is not None and not isinstance(raw_staged_segs, dict):
                unreadable = True
                staged_segs = {}
            else:
                staged_segs = raw_staged_segs or {}
            raw_staged_rec = staged_segs.get(str(number - 1))
            if raw_staged_rec is not None and not isinstance(raw_staged_rec, dict):
                unreadable = True
                staged_rec = {}
            else:
                staged_rec = raw_staged_rec or {}
            billing_unreadable |= bad_billing(staged_rec)
            if segments._staged_publication_pending(seg_edit, staged_rec):
                blocking.append({
                    "kind": "segment_edit", "key_or_number": number,
                    "provider": staged_rec.get("provider") or "runninghub",
                    "state": "publishing" if seg_edit.get("publishing") else "generated",
                    "task_id": str(staged_rec["task"]) if staged_rec.get("task") else None,
                    "file": "inputs/segment-edit.json",
                })
            elif staged_rec.get("submission_unknown") and not staged_rec.get("task"):
                blocking.append({
                    "kind": "segment_edit", "key_or_number": number,
                    "provider": staged_rec.get("provider") or "runninghub",
                    "state": "submission_unknown", "task_id": None, "file": staged_rel,
                })
            elif segments.staged_task_unresolved(staged_rec, staged_dir=staged_path.parent, number=number):
                blocking.append({
                    "kind": "segment_edit", "key_or_number": number,
                    "provider": staged_rec.get("provider") or "runninghub",
                    "state": "task_pending", "task_id": str(staged_rec["task"]), "file": staged_rel,
                })
            elif segments._staged_clip_uncommitted(
                staged_rec, staged_dir=staged_path.parent, number=number, demo=demo,
            ):
                blocking.append({
                    "kind": "segment_edit", "key_or_number": number,
                    "provider": staged_rec.get("provider") or "runninghub",
                    "state": "generated",
                    "task_id": str(staged_rec["task"]) if staged_rec.get("task") else None,
                    "file": staged_rel,
                })

    return blocking, unreadable, billing_unreadable


def _extract_job_title(request: dict | None, output_dir: Path | str) -> str:
    out_name = Path(output_dir).name if output_dir else ""
    if not isinstance(request, dict):
        return out_name
    if request.get("kind") == "film":
        script = request.get("film") if isinstance(request.get("film"), dict) else {}
        title = str(script.get("title") or "").strip()
        return title or out_name
    prompt = str(request.get("prompt") or "")
    for line in prompt.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:32]
    return out_name


def _planned_totals(request: dict | None) -> tuple[int, int]:
    if not isinstance(request, dict):
        return 0, 0
    if request.get("kind") == "one":
        return 0, 1
    script = request.get("film")
    if not isinstance(script, dict) or not isinstance(script.get("shots"), list):
        return 0, 0
    try:
        from h3ref import film
        segs = film.plan(script["shots"], enforce_limit=False)
        mode = request.get("frames") or "shot"
        total_frames = sum(
            1 for seg in segs for p in film_refs(script, seg, mode) if p["kind"] == "frame"
        )
        return total_frames, len(segs)
    except (Exception, SystemExit):
        return 0, 0


def _unlink_with_retry(path: Path) -> None:
    attempts = 5 if os.name == "nt" else 1
    for attempt in range(attempts):
        try:
            control.safe_unlink_child(path.parent, path.name)
            return
        except PermissionError:
            if attempt + 1 == attempts:
                raise
            time.sleep(0.05 * (attempt + 1))


def _unsubmitted_frame_edit(edit):
    from .storyboard import unsubmitted_frame_pending

    return bool(unsubmitted_frame_pending(edit) and not any(
        edit.get(key) for key in ("error", "task_failed", "moderation_error")
    ))


def _frame_edit_safe_to_route_away(edit, bad, *, out_dir=None):
    from .storyboard import frame_edit_task_pending

    if bad:
        return False
    if not edit or edit.get("applied"):
        return True
    if _frame_edit_blocks_discard(edit):
        return False
    staged = None
    if out_dir is not None:
        try:
            staged = _pending_frame_has_output(out_dir, edit.get("revision"))
        except (ValueError, OSError):
            return False
    if edit.get("task_failed") or edit.get("moderation_error"):
        return _valid_frame_key(edit.get("key")) and (
            not _frame_edit_has_billing(edit) or control.valid_revision(edit.get("revision"))
            or bool(edit.get("task") and (not film.has_prior_billing(edit)
                    or frames.finite_nonnegative_number(edit.get("cny")) is not None))
        )
    return not (
        staged or _frame_edit_has_billing(edit) or frame_edit_task_pending(edit)
    )


def _save_discarded_frame_error(out, edit, error):
    job = film.Job(out)
    with job.lock:
        live = job.state["frames"].get(edit["key"]) or {}
        if (frames.task_pending(live) or (live.get("submission_unknown") and not live.get("task"))
                or (live.get("file") and not live.get("error") and not live.get("moderation_error"))):
            return
        prompt = edit.get("prompt", "")
        prompt_updates = {"failed_prompt": prompt} if live.get("file") else {"prompt": prompt, "failed_prompt": None}
        job.put("frames", edit["key"], durable=True, error=error, task=None, task_failed=False,
                moderation_error=None, **prompt_updates)


def _frame_edit_blocker(request, pending, storyboard, context, total_segs):
    from . import segments
    from .storyboard import frame_edit_conflicts_with_live

    key = pending.get("key")
    if not isinstance(key, str):
        return {"kind": "frame", "key_or_number": None}
    number = next((frame["segment"] for frame in storyboard if frame["key"] == key), None)
    if number is not None:
        out = Path(request["output_dir"])
        last = number if request.get("frames") == "shot" else total_segs
        for affected in range(number, last + 1):
            live = context["records"].get(str(affected - 1), {})
            if segments.segment_mutation_locked(out, affected, live, {}, {}, demo=request.get("demo")):
                return {"kind": "segment", "key_or_number": affected}
    state_doc = context.get("state")
    frames_map = state_doc.get("frames") if isinstance(state_doc, dict) else None
    live = frames_map.get(key, {}) if isinstance(frames_map, dict) else {}
    if key and not request.get("demo") and isinstance(live, dict) and frame_edit_conflicts_with_live(pending, live):
        return {"kind": "frame", "key_or_number": key}
    return None


def _retrievable_frame_edit(edit):
    from .storyboard import frame_edit_task_pending

    return bool(edit and not edit.get("applied") and not edit.get("submission_unlocked")
                and _valid_frame_key(edit.get("key")) and control.valid_revision(edit.get("revision"))
                and not (edit.get("submission_unknown") and not edit.get("task"))
                and (frame_edit_task_pending(edit) or edit.get("downloaded")))


class Jobs:
    def __init__(self, root, storage):
        self.root, self.storage = root, storage
        self.lock = threading.RLock()
        self.records = {}
        self.children = {}
        self._uncleaned_children = {}
        self._uncleaned_worker_locks = {}
        self._pending_worker_locks = {}
        self._run_states = {}
        self._log_trackers = {}
        self._log_cursor_anchors: OrderedDict[tuple[str, int, int], str] = OrderedDict()
        self._summary_cache = {}
        self._summary_cache_lock = threading.Lock()
        self._record_generation = {}
        self._secrets_lock = threading.Lock()
        self.secrets = set()
        self.closing = False
        self._probing_launch = False
        self.before_video_launch = None
        self.env_provider = None
        (storage / "jobs").mkdir(parents=True, exist_ok=True)
        pending_orphan_stops = []
        for path in sorted((storage / "jobs").glob("*.json")):
            record, bad_record = _safe_read_json_dict(path)
            if bad_record or record is None:
                continue
            if "id" not in record or "status" not in record:
                continue
            if not isinstance(record["id"], str) or not JOB_ID_RE.fullmatch(record["id"]):
                continue
            if record["id"] != path.stem:
                continue
            if (not isinstance(record.get("output_dir"), str) or not record["output_dir"].strip()
                    or record.get("kind") not in ("one", "film") or not isinstance(record.get("created_at"), str)):
                continue
            dirty = False
            if record["status"] in ACTIVE_STATUSES:
                self._replay_log_alerts_from_disk(record["id"], record)
                for stale_key in ("progress_summary", "has_unsettled_tasks", "state_unreadable", "cost_cny", "billing_complete"):
                    record.pop(stale_key, None)
                out_dir = record.get("output_dir")
                pid = record.get("pid")
                if pid is None:
                    pid = _recoverable_worker_group(record)
                    if pid is not None:
                        record["pid"] = pid
                        record.pop("pid_identity", None)
                pid_id = record.get("pid_identity")
                reused = _pid_reused(pid, pid_id)
                if os.name == "nt":
                    locked = bool(pid and pid != os.getpid() and not reused and process_alive(pid)) or worker_locked(out_dir)
                else:
                    if worker_locked is _DEFAULT_WORKER_LOCKED:
                        lock_busy = probe_worker_lock(out_dir) != "unlocked"
                    else:
                        lock_busy = bool(worker_locked(out_dir))
                    locked = lock_busy or (not reused and _posix_group_alive(pid))
                verified_stop = record["status"] == "stopping" and _has_terminable_workbench_orphan(record)
                if not locked and not verified_stop:
                    prev_status = record["status"]
                    staged_frame_revision = record.pop("restart_staged_frame_revision", None)
                    prev_restart_op = record.pop("restart_prev_operation", None)
                    prev_restart_status = record.pop("restart_prev_status", None)
                    prev_restart_error = record.pop("restart_prev_error", None)
                    record.pop("pid", None)
                    record.pop("pid_identity", None)
                    record.pop("stop_requested", None)
                    record.pop("orphan_lock_unkeyed", None)
                    restored_pre_restart = False
                    if prev_status == "queued" and not pid and record.get("kind") == "film" and out_dir:
                        raw_req_p = os.path.join(os.fspath(out_dir), "inputs", "request.json")
                        req_p = control.safe_inputs_child(out_dir, "request.json") if os.path.isfile(raw_req_p) else None
                        if req_p is not None:
                            raw_req, req_bad = _safe_read_json_dict(req_p)
                            if not req_bad and isinstance(raw_req, dict):
                                eff_req_op = raw_req.get("operation") if raw_req.get("operation") is not None else "pipeline"
                                if (
                                    isinstance(eff_req_op, str)
                                    and eff_req_op in _VALID_FILM_OPERATIONS
                                    and eff_req_op != record.get("operation")
                                ):
                                    if record.get("operation") == "frame" and staged_frame_revision:
                                        pending, bad = _safe_read_json_dict(Path(out_dir) / "inputs" / "frame-edit.json")
                                        if not bad and _unsubmitted_frame_edit(pending) and pending.get("revision") == staged_frame_revision:
                                            try:
                                                control.safe_unlink_child(Path(out_dir) / "inputs", "frame-edit.json")
                                            except OSError as exc:
                                                sys.stderr.write(
                                                    f"[WARN] failed to unlink staged frame-edit.json for {record['id']}: {type(exc).__name__}\n"
                                                )
                                    record["operation"] = eff_req_op
                                    if prev_restart_op == eff_req_op and prev_restart_status in SETTLED_STATUSES:
                                        record.update(status=prev_restart_status, error=prev_restart_error)
                                        restored_pre_restart = True
                    if not restored_pre_restart:
                        if prev_status == "stopping":
                            record.update(status="stopped", error=None)
                        else:
                            record.update(status="interrupted", error=message("interrupted", record.get("lang", "en")))
                    if out_dir:
                        self._restore_drain_operation_if_needed(
                            out_dir, record, persist_record=lambda rec, p=path: write_json(p, rec)
                        )
                        self._heal_frame_failure_downgrade_if_needed(out_dir, record)
                    self._persist_settled_summary_fields(
                        record,
                        require_state_file=bool(pid or prev_status != "queued" or record.get("state_seeded")),
                    )
                elif record["status"] == "stopping":
                    if verified_stop:
                        # Resume the interrupted /stop instead of dropping it to 'interrupted'.
                        previous_op = record.get("operation_id")
                        prev_unkeyed = bool(record.get("orphan_lock_unkeyed"))
                        expected_lock_op = _expected_orphan_lock_op(record)
                        op_id = previous_op or uuid.uuid4().hex
                        if not previous_op:
                            record["operation_id"] = op_id
                            record["orphan_lock_unkeyed"] = True
                        if out_dir:
                            try:
                                control.write_control_file(
                                    out_dir,
                                    {"action": "stop", "requested_at": time.time(), "operation_id": op_id},
                                )
                            except OSError:
                                pass
                        rs = RunState(op_id)
                        rs.stop_started = True
                        self._run_states[record["id"]] = rs
                        pending_orphan_stops.append(
                            (record["id"], op_id, pid, pid_id, out_dir, rs, expected_lock_op, previous_op, prev_unkeyed)
                        )
                    else:
                        record.update(
                            status="interrupted",
                            error=message("interrupted", record.get("lang", "en")),
                            stop_requested=True,
                        )
                else:
                    record.update(status="interrupted", error=message("interrupted", record.get("lang", "en")))
                dirty = True
            elif record.get("cleanup_failed"):
                prev_log_offset = record.get("log_alert_offset")
                self._replay_log_alerts_from_disk(record["id"], record)
                dirty = record.get("log_alert_offset") != prev_log_offset
                out_dir = record.get("output_dir")
                if os.name != "nt":
                    pid = record.get("pid")
                    reused = _pid_reused(pid, record.get("pid_identity"))
                    has_lock_file = bool(out_dir and (Path(out_dir) / "inputs" / "worker.lock").exists())
                    still_live = (
                        worker_locked(out_dir)
                        or (not reused and _posix_group_alive(pid))
                        or (not has_lock_file and not reused and bool(pid and pid != os.getpid() and process_alive(pid)))
                    )
                    if not still_live:
                        record.pop("pid", None)
                        record.pop("pid_identity", None)
                        record["cleanup_failed"] = False
                        record["cleanup_resolved"] = True
                        for stale_key in ("progress_summary", "cost_cny", "billing_complete"):
                            record.pop(stale_key, None)
                        if out_dir:
                            self._restore_drain_operation_if_needed(
                                out_dir, record, persist_record=lambda rec, p=path: write_json(p, rec)
                            )
                            self._heal_frame_failure_downgrade_if_needed(out_dir, record)
                        self._persist_settled_summary_fields(record, require_state_file=True)
                        dirty = True
                else:
                    pid = record.get("pid")
                    reused = _pid_reused(pid, record.get("pid_identity"))
                    if not (pid and pid != os.getpid() and not reused and process_alive(pid)) and not worker_locked(out_dir):
                        record.pop("pid", None)
                        record.pop("pid_identity", None)
                        record["cleanup_failed"] = False
                        record["cleanup_resolved"] = True
                        for stale_key in ("progress_summary", "cost_cny", "billing_complete"):
                            record.pop(stale_key, None)
                        if out_dir:
                            self._restore_drain_operation_if_needed(
                                out_dir, record, persist_record=lambda rec, p=path: write_json(p, rec)
                            )
                            self._heal_frame_failure_downgrade_if_needed(out_dir, record)
                        self._persist_settled_summary_fields(record, require_state_file=True)
                        dirty = True
            else:
                out_dir = record.get("output_dir")
                if record.get("kind") == "film" and record.get("operation") == "frames" and out_dir:
                    lock_free = not worker_locked(out_dir)
                    if lock_free:
                        self._heal_frame_failure_downgrade_if_needed(out_dir, record)
            if (
                record["status"] in SETTLED_STATUSES
                and record["status"] != "interrupted"
                and "orphan_lock_unkeyed" in record
            ):
                record.pop("orphan_lock_unkeyed", None)
                dirty = True
            if dirty:
                try:
                    write_json(path, record)
                except OSError:
                    pass
            self.records[record["id"]] = record
            self._record_generation[record["id"]] = 1
        for jid, op_id, pid, pid_id, out_dir, rs, expected_lock_op, previous_op, prev_unkeyed in pending_orphan_stops:
            try:
                self._spawn_orphan_stop_recovery(
                    jid, op_id, pid, pid_id, out_dir, rs, expected_lock_operation_id=expected_lock_op,
                )
            except RuntimeError:
                self._run_states.pop(jid, None)
                rec = self.records[jid]
                rec.update(status="interrupted", error=message("interrupted", rec.get("lang", "en")), stop_requested=True)
                _restore_orphan_stop_operation(rec, previous_op, prev_unkeyed)
                try:
                    self.save(rec)
                except OSError:
                    pass
        atexit.register(self.close)

    def _wait_submission_unknown_grace(self, identifier, out_dir, kind, is_alive, *, record=None) -> None:
        """Bounded stop grace when a remote submit is mid-flight so task_id can land before termination."""
        if not out_dir:
            return
        grace_sec = SUBMISSION_STOP_GRACE_ASYNC_SECONDS
        if grace_sec == SUBMISSION_STOP_GRACE_SECONDS:
            override = os.environ.get("H3_STOP_SUBMISSION_GRACE_SECONDS")
            if override is not None:
                try:
                    override_sec = float(override)
                except ValueError:
                    override_sec = -1.0
                if math.isfinite(override_sec) and override_sec >= 0.0:
                    grace_sec = override_sec
        grace_sec = min(grace_sec, SUBMISSION_STOP_GRACE_MAX_SECONDS)
        start = time.monotonic()
        grace_deadline = start + grace_sec
        initial_read_deadline = min(grace_deadline, start + 0.15)
        saw_unknown = False
        still_unknown = False
        while is_alive() and time.monotonic() < grace_deadline:
            try:
                items_now, unreadable = unsettled_tasks(out_dir, kind)
            except Exception:
                break
            if unreadable and (saw_unknown or time.monotonic() < initial_read_deadline):
                time.sleep(0.05)
                continue
            if not any(b.get("state") == "submission_unknown" for b in items_now):
                still_unknown = False
                break
            saw_unknown = True
            still_unknown = True
            time.sleep(0.05)
        if saw_unknown and still_unknown and is_alive():
            self.append_job_log(
                identifier,
                f"[WARN] submission_unknown remained after {grace_sec:.1f}s stop grace; terminating worker — verify remote provider before retrying.\n",
                record=record,
            )

    def _spawn_orphan_stop_recovery(
        self, identifier, expected_op, pid, pid_identity, out_dir, run_state, *, expected_lock_operation_id=None,
    ):
        """Complete a stop request for an orphan worker after verifying process ownership."""
        def _recover():
            err_text = None
            cleanup_failed = False
            with self.lock:
                rec_kind = (self.records.get(identifier) or {}).get("kind", "film")

            def _orphan_alive() -> bool:
                if _pid_reused(pid, pid_identity):
                    return bool(out_dir and probe_worker_lock(out_dir) == "held")
                if process_alive(pid):
                    return True
                if (os.name != "nt" and _posix_group_alive(pid)) or (out_dir and probe_worker_lock(out_dir) == "held"):
                    return True
                return False

            try:
                self._wait_submission_unknown_grace(identifier, out_dir, rec_kind, _orphan_alive)
                _terminate_verified_orphan(
                    pid, pid_identity, out_dir, expected_operation_id=expected_lock_operation_id,
                )
            except Exception as exc:
                cleanup_failed = True
                with self.lock:
                    lang = (self.records.get(identifier) or {}).get("lang", "en")
                err_text = self.redact(
                    message(
                        "job_stop_cleanup_failed",
                        lang,
                        pid=pid or identifier,
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                )
            with self.lock:
                cur = self.records.get(identifier)
                if cur is None or cur.get("operation_id") != expected_op or cur.get("status") != "stopping":
                    run_state.outcome = RunOutcome(identifier, "stopped", expected_op)
                    run_state.event.set()
                    if self._run_states.get(identifier) is run_state:
                        self._run_states.pop(identifier, None)
                    return
                for stale_key in ("progress_summary", "has_unsettled_tasks", "state_unreadable", "cost_cny", "billing_complete"):
                    cur.pop(stale_key, None)
                cur.pop("stop_requested", None)
                cur.pop("orphan_lock_unkeyed", None)
                if cleanup_failed:
                    cur.update(status="failed", error=err_text, cleanup_failed=True)
                else:
                    cur.pop("pid", None)
                    cur.pop("pid_identity", None)
                    cur.update(status="stopped", error=None)
                    if out_dir:
                        self._restore_drain_operation_if_needed(out_dir, cur, persist_record=self.save)
                self._persist_settled_summary_fields(cur, require_state_file=True)
                try:
                    self.save(cur)
                except OSError:
                    pass
                self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                self.invalidate_summary_cache(identifier)
                has_sub_unknown = False
                if out_dir and not cur.get("demo"):
                    try:
                        out_p = Path(out_dir)
                        if out_p.is_dir():
                            blk_now, _ = unsettled_tasks(out_p, cur.get("kind", "film"))
                            has_sub_unknown = any(b.get("state") == "submission_unknown" for b in blk_now)
                    except Exception:
                        pass
                run_state.cleanup_failed = cleanup_failed
                run_state.cleanup_error = err_text
                run_state.outcome = RunOutcome(
                    identifier,
                    cur["status"],
                    expected_op,
                    error=err_text if cleanup_failed else None,
                    cleanup_failed=cleanup_failed,
                    has_unsettled_tasks=bool(cur.get("has_unsettled_tasks")),
                    state_unreadable=bool(cur.get("state_unreadable")),
                    has_submission_unknown=has_sub_unknown,
                )
                run_state.event.set()
                if self._run_states.get(identifier) is run_state:
                    self._run_states.pop(identifier, None)

        threading.Thread(target=_recover, daemon=True).start()

    def redact(self, value):
        with self._secrets_lock:
            secrets = sorted(self.secrets, key=len, reverse=True)
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value

    def remember_secrets(self, env):
        with self._secrets_lock:
            for key, value in env.items():
                if not isinstance(value, str):
                    continue
                cleaned = value.strip()
                if len(cleaned) >= 8 and (key in SECRET_NAMES or key.endswith(("_API_KEY", "_SECRET", "_AUTH_TOKEN", "_OAUTH_TOKEN"))):
                    try:
                        cleaned.encode("utf-8")
                    except UnicodeEncodeError:
                        continue
                    self.secrets.add(cleaned)

    def save(self, record):
        write_json(self.storage / "jobs" / f"{record['id']}.json", record)

    def find(self, identifier):
        if identifier not in self.records:
            raise InputError("not_found", value=identifier)
        return self.records[identifier]

    def invalidate_summary_cache(self, identifier=None):
        with self._summary_cache_lock:
            if identifier is None:
                self._summary_cache.clear()
            else:
                self._summary_cache.pop(identifier, None)

    def _replay_log_alerts_from_disk(self, identifier: str, record: dict, *, max_bytes: int = 4 * 1024 * 1024) -> None:
        """Rebuild persisted alert counters from <id>.log on crash recovery so logged alerts never vanish."""
        saved_totals = self._saved_log_alert_totals(record)
        if saved_totals is None:
            record.update(log_alert_counts={"warn": 0, "error": 0}, log_alert_seq=0,
                          log_alert_in_traceback=False)
            record.pop("log_alert_offset", None)
        try:
            fd = self._open_safe_log_fd(identifier, for_append=False)
        except (OSError, InputError, JobLogUnsafeError):
            return
        if fd is None:
            return
        try:
            file_size = os.fstat(fd).st_size
            saved_offset = record.get("log_alert_offset")
            valid_offset = type(saved_offset) is int and 0 <= saved_offset <= file_size
            incremental = saved_totals is not None and valid_offset
            tracker = control.LogAlertTracker(in_traceback=incremental and record.get("log_alert_in_traceback") is True)
            if incremental:
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    stream.seek(saved_offset)
                    position = saved_offset
                    discard_tail = False
                    while position < file_size:
                        raw = stream.readline(min(65536 * 4, file_size - position))
                        if not raw:
                            break
                        position += len(raw)
                        if not discard_tail:
                            tracker.feed_text(raw.decode("utf-8", errors="replace"))
                        discard_tail = not raw.endswith(b"\n")
                    file_size = position
            else:
                start_pos = max(0, file_size - max_bytes)
                raw = self._fd_read_at(fd, start_pos, file_size - start_pos)
                if start_pos > 0 and self._fd_read_at(fd, start_pos - 1, 1) != b"\n":
                    nl = raw.find(b"\n")
                    raw = raw[nl + 1:] if nl != -1 else b""
                tracker.feed_text(raw.decode("utf-8", errors="replace"))
            if "log_alert_offset" in record and not valid_offset:
                saved_totals = None
            prev_warn, prev_err, prev_seq = saved_totals or (0, 0, 0)
            if incremental:
                new_warn = prev_warn + tracker.counts["warn"]
                new_err = prev_err + tracker.counts["error"]
                new_seq = prev_seq + tracker.seq
            else:
                new_warn = max(prev_warn, tracker.counts["warn"])
                new_err = max(prev_err, tracker.counts["error"])
                new_seq = max(prev_seq, tracker.seq, new_warn + new_err)
            record["log_alert_offset"] = file_size
            record["log_alert_in_traceback"] = tracker.in_traceback
            record["log_alert_seq"] = new_seq
            record["log_alert_counts"] = {"warn": new_warn, "error": new_err}
        except (OSError, ValueError):
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _saved_log_alert_totals(record):
        counts = record.get("log_alert_counts")
        if not isinstance(counts, dict):
            return None
        totals = (counts.get("warn"), counts.get("error"), record.get("log_alert_seq"))
        return totals if all(type(value) is int and value >= 0 for value in totals) else None

    def _log_tracker_for(self, identifier, record=None):
        tracker = self._log_trackers.get(identifier)
        if tracker is None:
            warn, error, seq = self._saved_log_alert_totals(record or {}) or (0, 0, 0)
            tracker = control.LogAlertTracker(
                warn=warn, error=error, seq=seq,
                in_traceback=(record or {}).get("log_alert_in_traceback") is True,
            )
            self._log_trackers[identifier] = tracker
        return tracker

    def _open_safe_log_fd(self, identifier: str, *, for_append: bool = False):
        if not isinstance(identifier, str) or not JOB_ID_RE.fullmatch(identifier):
            raise InputError("not_found", value=identifier)
        jobs_base = self.storage / "jobs"
        if control._has_symlink_ancestor(jobs_base):
            raise JobLogUnsafeError()
        if for_append:
            control.safe_mkdir_child(self.storage, "jobs")
        raw_path = jobs_base / f"{identifier}.log"
        if control.is_reparse_or_symlink(raw_path) or raw_path.is_dir():
            raise JobLogUnsafeError()

        if for_append:
            flags = (
                os.O_WRONLY | os.O_CREAT | os.O_APPEND
                | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
        else:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
        try:
            windows_base = _windows_dos_path(jobs_base.resolve(strict=True)) if sys.platform == "win32" else None
            with control._safe_child_location(jobs_base, raw_path.name) as (child, dir_fd):
                fd = os.open(child, flags, 0o600, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except IsADirectoryError as exc:
            raise JobLogUnsafeError() from exc
        except PermissionError as exc:
            if raw_path.is_dir() or control.is_reparse_or_symlink(raw_path):
                raise JobLogUnsafeError() from exc
            raise
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, getattr(errno, "ENXIO", -1)):
                raise JobLogUnsafeError() from exc
            raise

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise JobLogUnsafeError()
            if dir_fd is None:
                try:
                    if control._has_symlink_ancestor(raw_path) or not os.path.samestat(st, os.lstat(raw_path)):
                        raise OSError("Log path changed after open")
                    if windows_base is not None:
                        opened = _windows_dos_path(_windows_final_path(fd))
                        expected = windows_base / raw_path.name
                        if (
                            os.path.normcase(os.fspath(opened)) != os.path.normcase(os.fspath(expected))
                            or control._has_symlink_ancestor(opened)
                        ):
                            raise OSError("Opened log does not match the expected jobs log file")
                except OSError as exc:
                    raise JobLogUnsafeError() from exc
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        return fd

    def append_job_log(self, identifier, text, *, record=None):
        """Append redacted text to <id>.log and update alert counters atomically."""
        redacted = self.redact(str(text))
        if not redacted:
            return
        with self.lock:
            live_rec = self.records.get(identifier)
            if live_rec is None:
                return
            rec = record if (record is not None and record is live_rec) else live_rec
            try:
                fd = self._open_safe_log_fd(identifier, for_append=True)
                if fd is None:
                    return
                with os.fdopen(fd, "wb") as handle:
                    handle.write(redacted.encode("utf-8", errors="replace"))
                    handle.flush()
                    log_offset = os.fstat(handle.fileno()).st_size
            except (OSError, InputError):
                return
            tracker = self._log_tracker_for(identifier, rec)
            tracker.feed_text(redacted)
            rec["log_alert_seq"] = tracker.seq
            rec["log_alert_counts"] = tracker.counts
            rec["log_alert_offset"] = log_offset
            rec["log_alert_in_traceback"] = tracker.in_traceback
            self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
            if rec.get("status") in SETTLED_STATUSES:
                self.invalidate_summary_cache(identifier)

    def read_log_chunk(self, identifier, *, offset=0, limit=100000, generation=None):
        """Append-stable, symlink-safe, monotonic redacted byte-cursor reader."""
        if not isinstance(identifier, str) or not JOB_ID_RE.fullmatch(identifier):
            raise InputError("not_found", value=identifier)
        with self.lock:
            record = dict(self.find(identifier))
        status = record["status"]
        early_reset = bool(offset > 0 or generation is not None)
        fd = self._open_safe_log_fd(identifier, for_append=False)
        if fd is None:
            self._purge_log_cursor_anchors(identifier)
            return {
                "status": status, "offset": 0, "next_offset": 0,
                "chunk": "", "truncated": False, "reset": early_reset, "generation": None,
            }

        try:
            st = os.fstat(fd)
            file_size = st.st_size
            if file_size == 0:
                self._purge_log_cursor_anchors(identifier)
                return {
                    "status": status, "offset": 0, "next_offset": 0,
                    "chunk": "", "truncated": False, "reset": early_reset, "generation": None,
                }
            head_raw = os.pread(fd, min(512, file_size), 0) if hasattr(os, "pread") else self._fd_read_at(fd, 0, min(512, file_size))
            nl_idx = head_raw.find(b"\n")
            if nl_idx == -1:
                if status in ACTIVE_STATUSES and file_size < 512:
                    self._purge_log_cursor_anchors(identifier)
                    return {
                        "status": status, "offset": 0, "next_offset": 0,
                        "chunk": "", "truncated": False, "reset": early_reset, "generation": None,
                    }
                first_line_bytes = head_raw
            else:
                first_line_bytes = head_raw[:nl_idx + 1]
            line_hash = hashlib.sha256(first_line_bytes).hexdigest()[:16]
            current_gen = f"{st.st_ino}:{line_hash}"

            reset = bool(offset > 0 and (offset > file_size or (generation is not None and generation != current_gen)))
            if offset > 0 and generation is not None and not reset:
                with self.lock:
                    anchor = self._log_cursor_anchors.get((identifier, st.st_ino, offset))
                if anchor is not None and self._compute_log_cursor_anchor(fd, offset) != anchor:
                    reset = True
            if reset:
                self._purge_log_cursor_anchors(identifier)

            def _remember_cursor(cursor: int) -> None:
                if cursor <= 0:
                    return
                cursor_slot = (identifier, st.st_ino, cursor)
                anchor = self._compute_log_cursor_anchor(fd, cursor)
                with self.lock:
                    if self.closing or identifier not in self.records:
                        return
                    self._log_cursor_anchors[cursor_slot] = anchor
                    self._log_cursor_anchors.move_to_end(cursor_slot)
                    if len(self._log_cursor_anchors) > 256:
                        self._log_cursor_anchors.popitem(last=False)

            start_offset = 0 if reset else offset
            if start_offset >= file_size:
                _remember_cursor(file_size)
                return {
                    "status": status, "offset": start_offset, "next_offset": file_size,
                    "chunk": "", "truncated": False, "reset": reset, "generation": current_gen,
                }

            chunks: list[str] = []
            cursor = start_offset
            budget = int(limit)
            max_line_scan = max(budget + 1, 256 * 1024)

            # Realign mid-line incoming cursor to redact enclosing line safely without duplicating prefix text.
            if cursor > 0:
                prev_byte = self._fd_read_at(fd, cursor - 1, 1)
                if prev_byte != b"\n":
                    # Scan backward up to `limit` bytes to locate the true line start (prevents splitting secrets
                    # across an arbitrary 4096-byte lookback window). If no newline is found within `limit` bytes
                    # before `cursor`, the true logical line strictly exceeds `limit` and is truncated safely.
                    max_back = min(cursor, max(1, int(limit)))
                    scan_pos = cursor
                    remaining_back = max_back
                    line_start = None
                    while remaining_back > 0 and scan_pos > 0:
                        step = min(65536, remaining_back, scan_pos)
                        window = self._fd_read_at(fd, scan_pos - step, step)
                        last_nl = window.rfind(b"\n")
                        if last_nl != -1:
                            line_start = scan_pos - step + last_nl + 1
                            break
                        scan_pos -= step
                        remaining_back -= step
                    if line_start is None and scan_pos == 0:
                        line_start = 0
                    if line_start is None:
                        line_end, tail_len, _ = self._scan_line_end(fd, cursor, file_size, max_line_scan)
                        reported_len = max_back + tail_len
                        chunks.append(f"[line truncated: {reported_len} bytes]\n")
                        cursor = line_end
                        budget = 0
                    else:
                        # Scan forward from true line_start to find the end of this enclosing line.
                        line_end, line_len, reached_nl = self._scan_line_end(fd, line_start, file_size, max_line_scan)
                        if not reached_nl and status in ACTIVE_STATUSES and line_end == file_size and line_len <= limit:
                            _remember_cursor(start_offset)
                            return {
                                "status": status, "offset": start_offset, "next_offset": start_offset,
                                "chunk": "", "truncated": False, "reset": reset, "generation": current_gen,
                            }
                        if line_len > limit:
                            chunks.append(f"[line truncated: {line_len} bytes]\n")
                            cursor = line_end
                            budget = 0
                        else:
                            full_line = self._fd_read_at(fd, line_start, line_end - line_start)
                            prefix_decoded = full_line[:cursor - line_start].decode("utf-8", errors="replace")
                            full_decoded = full_line.decode("utf-8", errors="replace")
                            redacted_full = self.redact(full_decoded)
                            redacted_prefix = self.redact(prefix_decoded)
                            lcp = 0
                            max_lcp = min(len(redacted_full), len(redacted_prefix))
                            while lcp < max_lcp and redacted_full[lcp] == redacted_prefix[lcp]:
                                lcp += 1
                            chunks.append(redacted_full[lcp:])
                            consumed = line_end - cursor
                            cursor = line_end
                            budget = max(0, budget - consumed)

            withheld_active_eof = False
            if budget > 0 and cursor < file_size:
                raw = self._fd_read_at(fd, cursor, min(budget, file_size - cursor))
                last_nl = raw.rfind(b"\n")
                if last_nl != -1:
                    complete_raw = raw[:last_nl + 1]
                    chunks.append(self.redact(complete_raw.decode("utf-8", errors="replace")))
                    cursor += len(complete_raw)
                    if cursor + (len(raw) - len(complete_raw)) == file_size and status not in SETTLED_STATUSES:
                        withheld_active_eof = True
                else:
                    if cursor + len(raw) < file_size:
                        if cursor == start_offset:
                            line_end, line_len, _ = self._scan_line_end(fd, cursor, file_size, max_line_scan)
                            chunks.append(f"[line truncated: {line_len} bytes]\n")
                            cursor = line_end
                    else:
                        # At EOF without trailing newline.
                        if status in SETTLED_STATUSES:
                            chunks.append(self.redact(raw.decode("utf-8", errors="replace")))
                            cursor += len(raw)
                        else:
                            withheld_active_eof = True
            _remember_cursor(cursor)
            return {
                "status": status,
                "offset": start_offset,
                "next_offset": cursor,
                "chunk": "".join(chunks),
                "truncated": (cursor < file_size) and not withheld_active_eof,
                "reset": reset,
                "generation": current_gen,
            }
        finally:
            os.close(fd)

    def _purge_log_cursor_anchors(self, identifier: str) -> None:
        with self.lock:
            for key in tuple(self._log_cursor_anchors):
                if key[0] == identifier:
                    del self._log_cursor_anchors[key]

    @staticmethod
    def _compute_log_cursor_anchor(fd: int, cursor: int) -> str:
        tail_start = max(0, cursor - 64)
        mid_start = max(0, cursor // 2 - 32)
        mid_end = min(cursor, cursor // 2 + 32)
        mid = Jobs._fd_read_at(fd, mid_start, mid_end - mid_start)
        tail = Jobs._fd_read_at(fd, tail_start, cursor - tail_start)
        return hashlib.sha256(f"{cursor}:".encode("ascii") + mid + b"\x00" + tail).hexdigest()[:16]

    @staticmethod
    def _fd_read_at(fd: int, pos: int, size: int) -> bytes:
        if size <= 0:
            return b""
        if hasattr(os, "pread"):
            return os.pread(fd, size, pos)
        os.lseek(fd, pos, os.SEEK_SET)
        return os.read(fd, size)

    @classmethod
    def _scan_line_end(cls, fd: int, line_start: int, file_size: int, max_bytes: int) -> tuple[int, int, bool]:
        pos = line_start
        scan_end = min(file_size, line_start + max_bytes)
        while pos < scan_end:
            buf = cls._fd_read_at(fd, pos, min(65536, scan_end - pos))
            if not buf:
                break
            idx = buf.find(b"\n")
            if idx != -1:
                end = pos + idx + 1
                return end, end - line_start, True
            pos += len(buf)
        return pos, pos - line_start, False

    def artifacts(self, record, context=None):
        out = Path(record["output_dir"])
        result = []
        from . import segments
        context = context or segments.read_context({"output_dir": str(out)})
        if control._has_symlink_ancestor(out) or control.is_reparse_or_symlink(out):
            context["state_unreadable"] = True
            return []
        try:
            out_resolved = out.resolve()
        except OSError:
            context["state_unreadable"] = True
            return []
        # Deliberately exclude internal state / input copies and arbitrary files in the output folder.
        files = []
        for root_name in ("film.mp4", "clip.mp4", "report.md", "plan.json", "prompt.h3.txt"):
            if segments.is_safe_output_artifact_path(out, root_name) is not None:
                files.append(out / root_name)
        for folder in ("frames", "clips", "prompts"):
            folder_path = out / folder
            if control.is_reparse_or_symlink(folder_path):
                context["state_unreadable"] = True
                continue
            try:
                fst = os.stat(folder_path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                context["state_unreadable"] = True
                continue
            if not stat.S_ISDIR(fst.st_mode):
                continue
            try:
                if folder_path.resolve() != out_resolved / folder:
                    context["state_unreadable"] = True
                    continue
                entries = sorted(folder_path.iterdir())
            except OSError:
                context["state_unreadable"] = True
                continue
            for p in entries:
                if p.name.startswith("."):
                    continue
                if control.is_reparse_or_symlink(p):
                    # An invalid clip for a known paid task is recoverable without serving the link.
                    match = re.fullmatch(r"seg([1-9][0-9]*)\.mp4", p.name) if folder == "clips" else None
                    live = context["records"].get(str(int(match[1]) - 1), {}) if match else {}
                    if not segments.task_unresolved(live, out_dir=out, clip_path=f"{folder}/{p.name}"):
                        context["state_unreadable"] = True
                    continue
                rel_name = f"{folder}/{p.name}"
                if segments.is_safe_output_artifact_path(out, rel_name) is not None:
                    files.append(p)
        raw_pending_files = context["pending"].get("files") if isinstance(context.get("pending"), dict) else None
        pending_rev = context["pending"].get("revision") if isinstance(context.get("pending"), dict) else None
        if isinstance(raw_pending_files, dict):
            for name, raw_entry in raw_pending_files.items():
                if not segments.is_safe_pending_artifact_key(name):
                    context["state_unreadable"] = True
                    continue
                if segments.is_safe_output_artifact_path(out, name) is None:
                    context["state_unreadable"] = True
                    continue
                if isinstance(raw_entry, dict):
                    bad_ref = False
                    for field in ("previous", "next"):
                        val = raw_entry.get(field)
                        if val is not None and segments.is_safe_staged_artifact_path(out, pending_rev, val, name) is None:
                            bad_ref = True
                    if bad_ref:
                        context["state_unreadable"] = True
                        continue
                cand = out / name
                if cand not in files:
                    files.append(cand)
        elif raw_pending_files is not None:
            context["state_unreadable"] = True
        for path in files:
            if path.name.startswith("."):
                continue
            source = segments.visible_file(out, path.relative_to(out).as_posix(), context)
            if not source or path.suffix.lower() not in ARTIFACT_TYPES:
                continue
            token = segments.file_version(source, out, context)
            if not token:
                continue
            name = path.relative_to(out).as_posix()
            result.append({"name": name, "path": str(path), "kind": ARTIFACT_TYPES[path.suffix.lower()],
                           "role": "final" if name in ("film.mp4", "clip.mp4") else None,
                           "url": f"/api/jobs/{record['id']}/files/{quote(name)}?v={token}"})
        return result

    def snapshot(self, identifier, full=True, include_logs=True, *, _held_lock_dir=None):
        for _ in range(3):
            result = self._snapshot(identifier, full, include_logs=include_logs, _held_lock_dir=_held_lock_dir)
            if result is not None:
                return result
        raise InputError('segment_snapshot_changed')

    def _build_active_tasks(self, record, result, saved, context):
        if record["status"] in SETTLED_STATUSES:
            return []
        tasks = []
        if record["kind"] == "one":
            one_state = context.get("state") if isinstance(context.get("state"), dict) else {}
            lp = result.get("live_progress")
            if isinstance(lp, dict):
                tasks.append({
                    "kind": "segment",
                    "number": 1,
                    "stage": lp.get("stage"),
                    "step": lp.get("step"),
                    "max_steps": lp.get("max_steps"),
                    "node_label": lp.get("node_label"),
                    "vram_used_gb": lp.get("vram_used_gb"),
                    "vram_total_gb": lp.get("vram_total_gb"),
                    "elapsed_s": lp.get("elapsed_s"),
                    "queued": bool(lp.get("queued")),
                    "queue_position": lp.get("queue_position"),
                })
            elif one_state.get("task") and not one_state.get("terminal_failed"):
                url = str(one_state.get("comfyui_url") or "").strip()
                tasks.append({
                    "kind": "segment",
                    "number": 1,
                    "stage": one_state.get("provider") or "runninghub",
                    "step": None,
                    "max_steps": None,
                    "node_label": comfy.endpoint_label(url) if url else None,
                    "vram_used_gb": None,
                    "vram_total_gb": None,
                    "elapsed_s": None,
                    "queued": False,
                    "queue_position": None,
                })
            return tasks

        op = (saved or {}).get("operation") or record.get("operation") or "pipeline"
        review = result.get("review") or {}
        if op == "frame":
            return [{"kind": "frames", "done": 0, "failed": 0, "total": 1, "stage": "frame"}]
        if op in ("frames", "pipeline") and not review.get("ready") and (review.get("total") or 0) > 0:
            sb = result.get("storyboard") or []
            done = sum(1 for f in sb if f.get("url") and not f.get("task_pending") and not f.get("error"))
            failed = sum(1 for f in sb if f.get("error") and not f.get("task_pending"))
            return [{"kind": "frames", "done": done, "failed": failed, "total": int(review["total"]), "stage": "frames"}]
        if op in ("rewrite_prompts", "rewrite_segment"):
            rw = context.get("prompt_rewrite") or {}
            targets = rw.get("targets") if isinstance(rw.get("targets"), list) else []
            completed = rw.get("completed") if isinstance(rw.get("completed"), list) else []
            return [{"kind": "rewrite", "done": len(completed), "total": len(targets)}]

        seg_cards = result.get("segments") or []
        has_any_pending_seg = any(c.get("task_pending") for c in seg_cards)
        if op == "pipeline" and not has_any_pending_seg and seg_cards:
            needs_h3 = [c for c in seg_cards if not c.get("url") and not c.get("h3_prompt")]
            if needs_h3 and not (saved or {}).get("demo"):
                done_h3 = sum(1 for c in seg_cards if c.get("h3_prompt") or c.get("url"))
                return [{"kind": "rewrite", "done": done_h3, "total": len(seg_cards)}]

        for card in seg_cards:
            lp = card.get("live_progress")
            if isinstance(lp, dict):
                tasks.append({
                    "kind": "segment",
                    "number": card["number"],
                    "stage": lp.get("stage"),
                    "step": lp.get("step"),
                    "max_steps": lp.get("max_steps"),
                    "node_label": lp.get("node_label") or card.get("node_label"),
                    "vram_used_gb": lp.get("vram_used_gb"),
                    "vram_total_gb": lp.get("vram_total_gb"),
                    "elapsed_s": lp.get("elapsed_s"),
                    "queued": bool(lp.get("queued")),
                    "queue_position": lp.get("queue_position"),
                })
            elif card.get("task_pending"):
                tasks.append({
                    "kind": "segment",
                    "number": card["number"],
                    "stage": card.get("provider") or "runninghub",
                    "step": None,
                    "max_steps": None,
                    "node_label": card.get("node_label"),
                    "vram_used_gb": None,
                    "vram_total_gb": None,
                    "elapsed_s": None,
                    "queued": False,
                    "queue_position": None,
                })
        return tasks

    def _compute_recovery_action(self, record, result, saved, context, active_frame, *, can_retrieve=None):
        if record["status"] in ACTIVE_STATUSES:
            return None, None
        if can_retrieve is None:
            can_retrieve = not result.get("state_unreadable")
        blocking_target = None
        if record["kind"] == "one":
            one_state = context.get("state") if isinstance(context.get("state"), dict) else {}
            if (one_state.get("submission_unknown") and not one_state.get("task")) or one_state.get("terminal_failed"):
                return "jump_blocker", {"kind": "clip", "key_or_number": 1}
            if (can_retrieve and (saved is not None or result.get("can_resume_video") is not False)
                    and record["status"] in SETTLED_STATUSES and one_state.get("task")
                    and not (_has_safe_one_clip(Path(record["output_dir"])) and film.video_download_recorded(one_state))):
                return "retrieve_only", None
            if record["status"] in RESUMABLE_STATUSES and result.get("can_resume_video") is not False:
                return "resume_pipeline", None
            return None, None

        sb = result.get("storyboard") or []
        segs = result.get("segments") or []
        op = (saved or {}).get("operation") or record.get("operation") or "pipeline"

        from . import segments as seg_mod

        for f in sb:
            if f.get("submission_unknown"):
                blocking_target = {"kind": "frame", "key_or_number": f["key"]}
                break
        if blocking_target is None:
            for c in segs:
                if c.get("submission_unknown") or seg_mod.card_terminal_blocked(c, context):
                    blocking_target = {"kind": "segment", "key_or_number": c["number"]}
                    break
        if blocking_target is None and op in ("frames", "frame"):
            for f in sb:
                if f.get("error") and not f.get("task_pending"):
                    blocking_target = {"kind": "frame", "key_or_number": f["key"]}
                    break

        has_unknown_seg = any(c.get("submission_unknown") for c in segs)
        has_inflight_seg = any(c.get("task_pending") for c in segs)
        has_unsubmitted_seg = any(
            not c.get("url") and not c.get("task_pending") and not c.get("terminal_failed") and not c.get("submission_unknown")
            for c in segs
        )
        has_blocking_seg = any(c.get("submission_unknown") or seg_mod.card_terminal_blocked(c, context) for c in segs)

        has_unknown_frame = any(f.get("submission_unknown") for f in sb) or bool(active_frame.get("submission_unknown") and not active_frame.get("task"))
        has_inflight_frame = any(f.get("task_pending") for f in sb)
        has_unsubmitted_frame = any(not f.get("url") and not f.get("task_pending") and not f.get("error") for f in sb)

        seg_request = saved or {"output_dir": record["output_dir"]}
        has_locked_seg_edit = seg_mod.pending_edit_locked(seg_request, context)
        has_locked_frame_edit = not _frame_edit_safe_to_route_away(
            active_frame, False, out_dir=Path(record["output_dir"]) if record.get("output_dir") else None,
        )
        if blocking_target is None and has_locked_seg_edit and not result.get("state_unreadable"):
            blocking_target = {"kind": "segment", "key_or_number": context["pending"]["number"]}
        if blocking_target is None and has_locked_frame_edit and active_frame.get("key") and not result.get("state_unreadable"):
            blocking_target = {"kind": "frame", "key_or_number": active_frame["key"]}
        if (op == "frame" and _retrievable_frame_edit(active_frame)
                and can_retrieve and record["status"] in SETTLED_STATUSES):
            edit_blocker = _frame_edit_blocker(seg_request, active_frame, sb, context, len(segs))
            if edit_blocker is not None:
                return "jump_blocker", edit_blocker
            return "retrieve_only", blocking_target
        if op == "segment" and seg_mod.edit_retrievable(seg_request, context) and can_retrieve and record["status"] in SETTLED_STATUSES:
            return "retrieve_only", blocking_target
        if not has_locked_frame_edit and result.get("can_resume_frames") and result.get("can_resume_video") is not False:
            if has_inflight_frame and (
                (has_locked_seg_edit and has_inflight_seg and not result.get("can_resume_pipeline"))
                or (not has_unsubmitted_frame and not has_unknown_frame)
            ):
                return "retrieve_only", blocking_target
            return "resume_frames", blocking_target
        if (
            has_inflight_frame
            and (has_unknown_frame or result.get("can_resume_video") is False)
            and not has_locked_frame_edit
            and can_retrieve
            and record["status"] in SETTLED_STATUSES
        ):
            return "retrieve_only", blocking_target
        if (
            has_inflight_seg
            and not has_locked_seg_edit
            and not has_locked_frame_edit
            and can_retrieve
            and (result.get("can_resume_pipeline") or record["status"] in SETTLED_STATUSES)
        ):
            if (
                has_blocking_seg or not has_unsubmitted_seg or result.get("can_resume_video") is False
                or (record["status"] == "succeeded" and not result.get("can_resume_pipeline"))
            ):
                return "retrieve_only", blocking_target
        if (
            not has_locked_frame_edit and result.get("can_resume_video") is not False
            and (result.get("can_resume_pipeline") or (
                record["status"] in RESUMABLE_STATUSES and not result.get("can_continue")
                and not (result.get("can_assemble") and result.get("pending_assembly"))
            ))
        ):
            if op == "frame" and active_frame and not active_frame.get("applied"):
                return "resume_frames", blocking_target
            return "resume_pipeline", blocking_target
        if blocking_target is not None and (record["status"] in RESUMABLE_STATUSES or result.get("frame_failures", 0) > 0 or result.get("can_resume_video") is False):
            return "jump_blocker", blocking_target
        return None, None

    def _snapshot(self, identifier, full=True, include_logs=True, *, _held_lock_dir=None):
        with self.lock:
            live_rec = self.find(identifier)
            if live_rec.get("status") == "interrupted" and live_rec.get("stop_requested"):
                owned, _ = self._record_owns_live_process(live_rec, mutate_stale=True, _held_lock_dir=_held_lock_dir)
                if not owned:
                    live_rec.pop("stop_requested", None)
                    live_rec.pop("orphan_lock_unkeyed", None)
                    live_rec.update(status="stopped", error=None)
                    if live_rec.get("output_dir"):
                        self._restore_drain_operation_if_needed(
                            Path(live_rec["output_dir"]), live_rec, persist_record=self.save
                        )
                    self._persist_settled_summary_fields(live_rec, require_state_file=True)
                    try:
                        self.save(live_rec)
                    except OSError:
                        pass
                    self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                    self.invalidate_summary_cache(identifier)
            record = dict(live_rec)
            result = {k: v for k, v in record.items() if k not in ("pid", "lang", "state_seeded")}
            result["can_stop"] = record["status"] in ACTIVE_STATUSES or (
                record["status"] == "interrupted"
                and _has_terminable_workbench_orphan(record)
            )
            if not full:
                return result
        from . import segments
        out = Path(record["output_dir"])
        dir_state = _probe_output_dir_state(out)
        out_is_dir = dir_state == "dir"
        dir_bad = dir_state == "unreadable"
        context = segments.read_context({"output_dir": record["output_dir"]}) if out_is_dir else {
            "pending_stamp": (None, None), "state": {}, "records": {}, "pending": {}, "prompt_rewrite": {}, "state_unreadable": dir_bad,
        }
        artifacts = self.artifacts(record, context) if out_is_dir else []
        if include_logs:
            fd = self._open_safe_log_fd(identifier, for_append=False)
            if fd is None:
                result["logs"] = ""
            else:
                try:
                    file_size = os.fstat(fd).st_size
                    tail_cap = 100000
                    start_pos = max(0, file_size - tail_cap)
                    if start_pos == 0:
                        raw_bytes = self._fd_read_at(fd, 0, file_size)
                        result["logs"] = self.redact(raw_bytes.decode("utf-8", errors="replace"))
                    else:
                        prev_byte = self._fd_read_at(fd, start_pos - 1, 1)
                        raw_bytes = self._fd_read_at(fd, start_pos, file_size - start_pos)
                        if prev_byte == b"\n":
                            result["logs"] = self.redact(raw_bytes.decode("utf-8", errors="replace"))
                        else:
                            first_nl = raw_bytes.find(b"\n")
                            if first_nl != -1:
                                result["logs"] = self.redact(raw_bytes[first_nl + 1:].decode("utf-8", errors="replace"))
                            else:
                                result["logs"] = f"[line truncated: >{tail_cap} bytes]\n"
                finally:
                    os.close(fd)
        else:
            result["logs"] = None
        report = next((a for a in artifacts if a["name"] == "report.md"), None)
        safe_report = segments.is_safe_output_artifact_path(out, "report.md") if report else None
        result["report"] = ""
        if safe_report:
            with self._secrets_lock:
                report_redactions = tuple(sorted((value.encode("utf-8", errors="surrogatepass") for value in self.secrets),
                                                 key=len, reverse=True))
            result["report"] = control.safe_read_text_bounded(safe_report, redactions=report_redactions)
        result["artifacts"] = artifacts
        frames_done = sum(a["name"].startswith("frames/") for a in artifacts)
        clips_done = sum(a["name"].startswith("clips/") and a["kind"] == "video" for a in artifacts)
        if record["kind"] == "one" and any(a["name"] == "clip.mp4" for a in artifacts):
            clips_done = 1
        persisted_prog = record.get("progress_summary") if isinstance(record.get("progress_summary"), dict) else {}
        frames_total, frames_bad = _safe_nonnegative_int(record.get("frames_total", persisted_prog.get("frames_total", 0)))
        clips_total, clips_bad = _safe_nonnegative_int(record.get("clips_total", persisted_prog.get("clips_total", 1 if record["kind"] == "one" else 0)))
        progress_bad = frames_bad or clips_bad
        result["progress"] = {
            "frames": frames_done,
            "frames_total": frames_total,
            "clips": clips_done,
            "clips_total": clips_total,
        }
        result.setdefault("title", record.get("title") or out.name)
        warn, error, seq = self._saved_log_alert_totals(record) or (0, 0, 0)
        result.update(log_alert_seq=seq, log_alert_counts={"warn": warn, "error": error})
        billing_unreadable = False
        if out_is_dir:
            blocking_items, state_unreadable, billing_unreadable = _scan_unsettled_tasks(out, record["kind"], demo=record.get("demo"))
            json_corrupt = bool(state_unreadable or context.get("state_unreadable") or progress_bad
                                or record.get("error_code") == "rollback_failed")
            has_unsettled = bool(blocking_items)
            legacy_untracked = (
                record.get("status") in RESUMABLE_STATUSES
                and ("has_unsettled_tasks" not in record or "state_unreadable" not in record)
            )
            if (
                not json_corrupt
                and not record.get("demo")
                and (has_unsettled or record.get("has_unsettled_tasks") or record.get("state_unreadable") or legacy_untracked)
            ):
                if _missing_expected_state_file(
                    out,
                    record,
                    require_operation_files=bool(
                        record.get("state_unreadable")
                        or record.get("has_unsettled_tasks")
                        or (legacy_untracked and record.get("status") != "failed")
                    ),
                    require_staged_for_active_edit=bool(has_unsettled),
                ) is not None:
                    has_unsettled = bool(has_unsettled or record.get("has_unsettled_tasks"))
                    json_corrupt = True
            result["has_unsettled_tasks"] = has_unsettled
            result["has_submission_unknown"] = any(b.get("state") == "submission_unknown" for b in blocking_items)
            result["state_unreadable"] = json_corrupt
        else:
            missing_flags = (
                not record.get("demo")
                and ("has_unsettled_tasks" not in record or "state_unreadable" not in record)
            )
            has_unsettled = bool(record.get("has_unsettled_tasks", False))
            offline_cost, cost_bad = _safe_finite_float(record.get("cost_cny"))
            json_corrupt = bool(
                cost_bad or progress_bad
                or
                record.get("state_unreadable", False)
                or dir_bad
                or missing_flags
                or (not record.get("demo") and has_unsettled)
            )
            result["has_unsettled_tasks"] = has_unsettled
            result["has_submission_unknown"] = False
            result["state_unreadable"] = json_corrupt
        result["output_dir_missing"] = not out_is_dir
        result.update(
            storyboard=[], character_references=[], pending_video=False, can_continue=False, review=None, review_needed=False,
            segments=[], assembly=None, pending_assembly=False, can_assemble=False, can_rewrite_prompts=False, missing_h3_count=0,
            live_progress=None, can_resume_frames=False, can_resume_pipeline=False, active_tasks=[],
            recovery_action=None, blocking_target=None,
            cost={"frames_cny": 0.0, "video_cny": 0.0, "total_cny": 0.0, "gpu_seconds": 0.0}, cost_cny=0.0,
        )
        saved = None
        active_frame = {}
        billing_complete = not out_is_dir and record.get("billing_complete", bool(record.get("demo"))) is True
        if not out_is_dir:
            result["cost_cny"] = result["cost"]["total_cny"] = offline_cost
            if record["kind"] == "one":
                result["cost"]["video_cny"] = offline_cost
        if record["kind"] == "one":
            one_state = dict(context["state"]) if isinstance(context.get("state"), dict) else {}
            if record["status"] in ACTIVE_STATUSES and isinstance(one_state.get("live_progress"), dict):
                result["live_progress"] = dict(one_state["live_progress"])
            if out_is_dir:
                saved, req_bad = _load_validated_request(out, record)
            else:
                saved, req_bad = None, False
            if saved is not None:
                result["title"] = record.get("title") or _extract_job_title(saved, out)
            elif req_bad:
                json_corrupt = True
                result["state_unreadable"] = True
            if out_is_dir:
                if record.get("demo"):
                    billing_complete = True
                else:
                    one_clip = _probe_nonempty_regular_file(out, "clip.mp4")
                    billing_complete = one_clip is not None and _record_billing_complete(
                        one_state, has_output=bool(one_state.get("file") or one_clip), segment=True,
                    )
            film.collapse_prior_billing(one_state, segment=True)
            raw_cny, bad_cny = _safe_finite_float(one_state.get("cny"))
            raw_run_s, bad_run_s = _safe_finite_float(one_state.get("run_s"))
            billing_unreadable |= bad_cny or bad_run_s
            result["can_resume_video"] = (
                out_is_dir
                and saved is not None
                and not json_corrupt
                and not billing_unreadable
                and not bool(
                    (one_state.get("submission_unknown") and not one_state.get("task"))
                    or one_state.get("terminal_failed")
                )
            )
            video_cny = round(raw_cny, 4)
            gpu_s = round(raw_run_s, 2)
            if out_is_dir:
                result["cost"] = {"frames_cny": 0.0, "video_cny": video_cny, "total_cny": video_cny, "gpu_seconds": gpu_s}
                result["cost_cny"] = video_cny
        if record["kind"] == "film":
            from .storyboard import can_edit_frames, character_references, frame_edit_task_pending, review_state, review_status, view
            req_path = control.safe_inputs_child(out, "request.json") if out_is_dir else None
            if out_is_dir:
                saved, req_bad = _load_validated_request(out, record)
            else:
                saved, req_bad = None, False
            if saved is None or not isinstance(saved.get("film"), dict) or not isinstance(saved["film"].get("shots"), list):
                result["output_dir_missing"] = (not out_is_dir) or (not req_bad and req_path is not None and not req_path.exists())
                if out_is_dir:
                    result["state_unreadable"] = True
                result["can_resume_video"] = False
                result["billing_complete"] = bool(billing_complete and not json_corrupt and not result["state_unreadable"])
                return result
            fe_snap_path = control.safe_inputs_child(out, "frame-edit.json")
            restore_op = saved.get("_restore_operation")
            restore_edit_name = _drain_restore_edit_name(restore_op)
            if record["status"] in SETTLED_STATUSES and restore_edit_name is not None:
                restore_edit, restore_bad = _read_drain_restore_edit(out, restore_edit_name)
                if restore_bad:
                    json_corrupt = True
                    result["state_unreadable"] = True
                elif restore_edit and not restore_edit.get("applied"):
                    saved = {**saved, "operation": restore_op}
                    if restore_op != "frame":
                        result["operation"] = restore_op
            result["title"] = record.get("title") or _extract_job_title(saved, out)
            if saved.get("operation") == "pipeline":
                raw_redo = saved.get("redo")
                if raw_redo is not None and (
                    not isinstance(raw_redo, list)
                    or any(not isinstance(x, int) or isinstance(x, bool) for x in raw_redo)
                ):
                    json_corrupt = True
                    result["state_unreadable"] = True
            raw_frames_map = context["state"].get("frames")
            if isinstance(raw_frames_map, dict):
                safe_frame_records = {k: v for k, v in raw_frames_map.items() if isinstance(v, dict)}
                if len(safe_frame_records) != len(raw_frames_map):
                    json_corrupt = True
                    result["state_unreadable"] = True
            else:
                safe_frame_records = {}
                if raw_frames_map is not None:
                    json_corrupt = True
                    result["state_unreadable"] = True
            try:
                result["character_references"] = character_references(saved, identifier)
                result["storyboard"] = view(saved, artifacts, can_edit_frames(saved, record["status"]), identifier,
                                            failed_only=record["status"] != "succeeded" and saved.get("operation") in ("frames", "frame"),
                                            records=None if saved.get("demo") else safe_frame_records)
                for frame in result["storyboard"]:
                    if frame.get("error"):
                        frame["error"] = self.redact(str(frame["error"]))
                result["review"] = review_status(saved, result["storyboard"])
            except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                result["state_unreadable"] = True
                result["can_resume_video"] = False
                result["can_continue"] = False
                result["billing_complete"] = False
                return result
            result["progress"]["frames_total"] = int(result["review"]["total"])
            result["frame_failures"] = sum(bool(frame.get("error")) for frame in result["storyboard"])
            rev_path = control.safe_inputs_child(out, "review.json")
            rev_doc, rev_bad = _safe_read_json_dict(rev_path) if rev_path is not None else (None, True)
            if rev_bad or (
                isinstance(rev_doc, dict)
                and rev_doc.get("dirty_segments") is not None
                and (
                    not isinstance(rev_doc.get("dirty_segments"), list)
                    or any(not isinstance(x, int) or isinstance(x, bool) for x in rev_doc.get("dirty_segments"))
                )
            ):
                json_corrupt = True
                result["state_unreadable"] = True
            result["pending_video"] = bool(review_state(out)["dirty_segments"])
            result["can_continue"] = (
                record["status"] in ("succeeded", "paused", "stopped")
                and result["review"]["ready"]
                and (saved.get("operation") == "frames" or result["pending_video"])
                and not json_corrupt
                and not result["state_unreadable"]
                and not context.get("state_unreadable")
            )
            raw_frame_pending, fe_bad = _safe_read_json_dict(fe_snap_path) if fe_snap_path is not None else (None, True)
            if fe_bad:
                json_corrupt = True
                result["state_unreadable"] = True
            active_frame = raw_frame_pending if isinstance(raw_frame_pending, dict) and raw_frame_pending and not raw_frame_pending.get("applied") else {}
            manual_frame_retry = bool(active_frame.get("submission_unlocked"))
            settled_dead_frame = bool(
                record["status"] in RESUMABLE_STATUSES and saved.get("operation") == "frame"
                and (manual_frame_retry or active_frame.get("task_failed") or active_frame.get("moderation_error")
                     or (not active_frame.get("task") and not active_frame.get("downloaded") and bool(active_frame.get("error"))))
                and not frame_edit_task_pending(active_frame)
                and not (active_frame.get("submission_unknown") and not active_frame.get("task"))
                and any((frame["task_pending"] or (not frame["url"] and not frame.get("error")))
                        for frame in result["storyboard"] if frame["key"] != active_frame.get("key"))
            )
            has_remaining_frame = any(
                frame["task_pending"] or (not frame["url"] and not frame.get("error"))
                for frame in result["storyboard"]
                if not (manual_frame_retry and frame["key"] == active_frame.get("key"))
            )
            unapplied_frame_edit = bool(saved.get("operation") == "frame" and active_frame and not active_frame.get("applied"))
            in_video_phase = bool(saved.get("operation") == "pipeline" and result["review"]["complete"])
            can_resume_frames_base = bool(
                record["status"] in SETTLED_STATUSES
                and bool(result["storyboard"])
                and has_remaining_frame
                and not active_frame.get("downloaded")
                and not frame_edit_task_pending(active_frame)
                and not (active_frame.get("submission_unknown") and not active_frame.get("task"))
                and not in_video_phase
                and (not unapplied_frame_edit or record["status"] == "succeeded" or settled_dead_frame)
            )
            if record["status"] == "succeeded":
                result["can_resume_frames"] = bool(
                    can_resume_frames_base
                    and (any(frame["task_pending"] for frame in result["storyboard"])
                         or (saved.get("operation") == "frame" and any(not frame["url"] and not frame.get("error") for frame in result["storyboard"])))
                )
            else:
                result["can_resume_frames"] = bool(
                    (can_resume_frames_base and (not unapplied_frame_edit or settled_dead_frame))
                    or settled_dead_frame
                )
            result["review_needed"] = result["can_continue"]
            editable_base = record["status"] in SETTLED_STATUSES and result["review"]["complete"]
            total_segs = len(result["review"]["plan"]["segments"])
            if not control.valid_reset_skipped_segments(saved, total_segs):
                json_corrupt = True
                result["state_unreadable"] = True
                result["can_continue"] = False
                result["review_needed"] = False
            result["progress"]["clips_total"] = total_segs
            affected_dirty = _dirty_affected_segments(saved, out, total_segs) if result["pending_video"] else set()
            editable_numbers = ({n for n in range(1, total_segs + 1) if n not in affected_dirty} if result["pending_video"] else None)
            editable = editable_base and not result["pending_video"]
            try:
                result["segments"] = segments.view(saved, artifacts, editable_base, context=context, editable_numbers=editable_numbers)
            except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                json_corrupt = True
                result["state_unreadable"] = True
                result["segments"] = []
            for card in result["segments"]:
                if card.get("error"):
                    card["error"] = self.redact(str(card["error"]))
                if record["status"] in ACTIVE_STATUSES and result["live_progress"] is None and isinstance(card.get("live_progress"), dict):
                    result["live_progress"] = {"segment": card["number"], **card["live_progress"]}
            raw_frames_state = context["state"].get("frames") if not saved.get("demo") else {}
            raw_segs_state = context["state"].get("segs") if not saved.get("demo") else {}
            if raw_frames_state is not None and not isinstance(raw_frames_state, dict):
                result["state_unreadable"] = True
                raw_frames_state = {}
            if raw_segs_state is not None and not isinstance(raw_segs_state, dict):
                result["state_unreadable"] = True
                raw_segs_state = {}
            frames_sum = 0.0
            for r in (raw_frames_state or {}).values():
                if isinstance(r, dict):
                    r = dict(r)
                    film.collapse_prior_billing(r)
                    val, bad = _safe_finite_float(r.get("cny"))
                    billing_unreadable |= bad
                    frames_sum += val
                else:
                    result["state_unreadable"] = True
            edit_complete, edit_frames, edit_video, edit_gpu = (
                (True, 0.0, 0.0, 0.0) if saved.get("demo") else _pending_edit_billing(out, context["state"])
            )
            billing_complete = edit_complete and _film_billing_complete(
                out, raw_frames_state or {}, raw_segs_state or {}, demo=bool(saved.get("demo")),
            )
            video_sum = 0.0
            gpu_sum = 0.0
            for r in (raw_segs_state or {}).values():
                if isinstance(r, dict):
                    r = dict(r)
                    film.collapse_prior_billing(r, segment=True)
                    val_cny, bad_cny = _safe_finite_float(r.get("cny"))
                    val_gpu, bad_gpu = _safe_finite_float(r.get("run_s"))
                    billing_unreadable |= bad_cny or bad_gpu
                    video_sum += val_cny
                    gpu_sum += val_gpu
                else:
                    result["state_unreadable"] = True
            frames_cny, f_ovf = _finalize_finite_sum(frames_sum + edit_frames, 4)
            video_cny, v_ovf = _finalize_finite_sum(video_sum + edit_video, 4)
            total_cny, t_ovf = _finalize_finite_sum(frames_cny + video_cny, 4)
            gpu_seconds, g_ovf = _finalize_finite_sum(gpu_sum + edit_gpu, 2)
            billing_unreadable |= f_ovf or v_ovf or t_ovf or g_ovf
            result["cost"] = {
                "frames_cny": frames_cny,
                "video_cny": video_cny,
                "total_cny": total_cny,
                "gpu_seconds": gpu_seconds,
            }
            result["cost_cny"] = total_cny
            result["segment_number"] = saved.get("segment") if saved.get("operation") in ("segment", "rewrite_segment") else None
            unfinished = [card for card in result['segments'] if not card['url'] or card['task_pending']
                          or segments.card_terminal_blocked(card, context)]
            raw_pending_seg = context['pending']
            pending_seg, pending_staged = segments.attempt_record(saved, context, raw_pending_seg.get('number', 0)) if raw_pending_seg else ({}, {})
            has_locked_pending_seg = segments.pending_edit_locked(saved, context)
            pending_superseded = bool(raw_pending_seg and not raw_pending_seg.get('applied') and not pending_seg)
            pending_card = next((c for c in result['segments'] if c['number'] == pending_seg.get('number')), None) if pending_seg else None
            pending_has_clip = bool(pending_card and pending_card.get('url')
                                    and not segments.card_terminal_blocked(pending_card, context))
            sibling_cards = [c for c in result['segments'] if c['number'] != pending_seg.get('number')] if pending_seg else []
            has_inflight_sibling = any(c['task_pending'] for c in sibling_cards)
            has_blocking_sibling = any(
                c['submission_unknown'] or segments.card_terminal_blocked(c, context)
                for c in sibling_cards
            )
            has_runnable_clipless_sibling = not has_blocking_sibling and any(
                not c['url'] and not c['terminal_failed'] and not c['submission_unknown']
                for c in sibling_cards
            )
            any_blocking_card = any(
                c['submission_unknown'] or segments.card_terminal_blocked(c, context)
                for c in result['segments']
            )
            any_runnable_unfinished = any(
                c['task_pending'] or (not c['url'] and not c['terminal_failed'] and not c['submission_unknown'])
                for c in result['segments']
            )
            can_resume_superseded = bool(
                pending_superseded
                and not any(c['submission_unknown'] for c in result['segments'])
                and (
                    any(c['task_pending'] for c in result['segments'])
                    or (any_runnable_unfinished and not any_blocking_card)
                )
            )
            pending_settled_dead = bool(
                pending_seg and not pending_seg.get('applied')
                and not pending_seg.get('publishing') and not pending_seg.get('generated')
                and not segments.staged_task_unresolved(
                    pending_staged, staged_dir=control.safe_staged_dir(out, pending_seg.get('revision')),
                    number=pending_seg.get('number'),
                )
                and not (pending_staged.get('submission_unknown') and not pending_staged.get('task'))
                and not segments._staged_clip_uncommitted(
                    pending_staged, staged_dir=control.safe_staged_dir(out, pending_seg.get('revision')),
                    number=pending_seg.get('number'), demo=saved.get('demo'),
                )
                and (
                    (pending_staged.get('terminal_failed') and (has_inflight_sibling or (pending_has_clip and has_runnable_clipless_sibling)))
                    or (record['status'] in RESUMABLE_STATUSES and not pending_staged.get('task')
                        and (pending_seg.get('error') or pending_staged.get('error')) and has_inflight_sibling)
                )
            )
            pending_clear = not raw_pending_seg or bool(raw_pending_seg.get('applied') or can_resume_superseded or pending_settled_dead)
            any_unknown_card = any(c['submission_unknown'] for c in result['segments'])
            has_inflight_card = any(c['task_pending'] for c in result['segments'])
            result['can_resume_pipeline'] = bool(
                (
                    (saved.get('operation') == 'segment' and (raw_pending_seg.get('applied') or can_resume_superseded or pending_settled_dead))
                    or (
                        saved.get('operation') in ('rewrite_segment', 'rewrite_prompts')
                        and pending_clear
                        and not any_unknown_card
                        and (
                            (record['status'] == 'succeeded' and (has_inflight_card or (any_runnable_unfinished and not any_blocking_card)))
                            or (record['status'] in RESUMABLE_STATUSES and has_inflight_card)
                        )
                    )
                )
                and not has_locked_pending_seg
                and unfinished and result['review']['complete'] and not result['pending_video']
            )
            if result['can_resume_pipeline']:
                result['segment_number'] = None
            if saved.get("operation") in ("frames", "frame", "assemble", "rewrite_segment", "rewrite_prompts") and not result["can_resume_pipeline"]:
                if saved.get("operation") in ("rewrite_segment", "rewrite_prompts"):
                    raw_prompt_rw = context.get("prompt_rewrite") or {}
                    if saved.get("operation") == "rewrite_segment" and raw_prompt_rw and not raw_prompt_rw.get("applied"):
                        rw_targets = [c for c in result["segments"] if not result["segment_number"] or c["number"] == result["segment_number"]]
                    else:
                        rw_targets = result["segments"]
                    result["can_resume_video"] = not any(card["submission_unknown"] for card in rw_targets)
                elif saved.get("operation") == "frames" or (saved.get("operation") == "frame" and result["can_resume_frames"]):
                    result["can_resume_video"] = not any(frame.get("submission_unknown") for frame in result["storyboard"])
                elif saved.get("operation") == "assemble":
                    result["can_resume_video"] = not any(card["submission_unknown"] for card in result["segments"])
                else:
                    result["can_resume_video"] = not bool(
                        (active_frame.get("submission_unknown") and not active_frame.get("task"))
                        or manual_frame_retry
                        or active_frame.get("task_failed") or active_frame.get("moderation_error")
                        or _frame_edit_blocker(saved, active_frame, result["storyboard"], context, total_segs)
                        or (not active_frame and any(frame.get("submission_unknown") for frame in result["storyboard"]))
                    )
            elif saved.get("operation") == "segment" and pending_superseded and not result["can_resume_pipeline"]:
                result["can_resume_video"] = False
            else:
                targets = [card for card in result["segments"] if result["segment_number"] is None or card["number"] == result["segment_number"]]
                has_unknown = any(card["submission_unknown"] for card in targets)
                is_pipeline_target = saved.get("operation") == "pipeline" or result["can_resume_pipeline"]
                redo_covered = set()
                if is_pipeline_target:
                    raw_redo = saved.get("redo") if not saved.get("reset_applied") else []
                    if isinstance(raw_redo, list):
                        redo_covered.update(n for n in raw_redo if type(n) is int and 1 <= n <= total_segs)
                    if control.valid_reset_skipped_segments(saved, total_segs):
                        redo_covered.update(saved.get("reset_skipped_segments", []))
                    if redo_covered and saved.get("frames") != "shot":
                        redo_covered = set(range(min(redo_covered), total_segs + 1))
                resuming_pipeline_frames = (
                    saved.get("operation") == "pipeline"
                    and not result["review"]["complete"]
                    and result["can_resume_frames"]
                )
                has_terminal = not resuming_pipeline_frames and any(
                    (segments.card_terminal_blocked(card, context) if is_pipeline_target else card["terminal_failed"])
                    and not (is_pipeline_target and card["number"] in redo_covered)
                    for card in targets
                )
                has_inflight = any(card["task_pending"] for card in targets)
                result["can_resume_video"] = not has_unknown and (
                    not has_terminal or (
                        (record["status"] in RESUMABLE_STATUSES or saved.get("operation") in ("rewrite_segment", "rewrite_prompts"))
                        and is_pipeline_target
                        and has_inflight
                    )
                )
            if (
                not result["can_resume_pipeline"]
                and (
                    result["can_resume_frames"]
                    or saved.get("operation") == "frames"
                    or (saved.get("operation") == "pipeline" and not result["review"]["complete"])
                )
                and any(frame.get("submission_unknown") for frame in result["storyboard"])
            ):
                result["can_resume_video"] = False
            if has_locked_pending_seg:
                operation = saved.get("operation")
                if result["can_resume_frames"] or not (
                    (operation == "frame" and _retrievable_frame_edit(active_frame))
                    or (operation == "segment" and segments.edit_retrievable(saved, context))
                ):
                    result["can_resume_video"] = False
                result["can_continue"] = False
                result["review_needed"] = False
            if not _frame_edit_safe_to_route_away(active_frame, False, out_dir=out):
                operation = saved.get("operation")
                if not (operation == "frame" and _retrievable_frame_edit(active_frame)):
                    result.update(can_resume_video=False, can_resume_frames=False, can_resume_pipeline=False)
                result.update(can_continue=False, review_needed=False)
            if result["can_continue"]:
                has_locked_affected = any(
                    (card["number"] in affected_dirty)
                    and (card["task_pending"] or card["submission_unknown"] or card["publishing"])
                    for card in result["segments"]
                )
                if has_locked_affected:
                    result["can_continue"] = False
                    result["review_needed"] = False
            try:
                result["assembly"] = segments.assembly_status(saved, context=context)
                result["pending_assembly"] = result["assembly"]["pending"]
            except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                json_corrupt = True
                result["state_unreadable"] = True
                result["assembly"] = {"version": None, "ready": False, "pending": False}
                result["pending_assembly"] = False
            if context.get("state_unreadable"):
                json_corrupt = True
                result["state_unreadable"] = True
            is_unreadable = bool(json_corrupt or result.get("state_unreadable") or billing_unreadable)
            if is_unreadable:
                result["can_resume_video"] = False
                result["can_resume_frames"] = False
                result["can_resume_pipeline"] = False
                result["can_continue"] = False
                result["review_needed"] = False
                for frame in result["storyboard"]:
                    frame["editable"] = False
                    frame["unlock_token"] = None
                    if "references_editable" in frame:
                        frame["references_editable"] = False
                for card in result["segments"]:
                    card.update(editable=False, can_regenerate=False, can_rewrite=False)
            has_locked_segment = has_locked_pending_seg or any(
                card["task_pending"] or card["submission_unknown"] or card["publishing"]
                for card in result["segments"]
            )
            result["can_assemble"] = (not is_unreadable) and editable and result["assembly"]["ready"] and not has_locked_segment
            result["can_rewrite_prompts"] = bool((not is_unreadable) and editable and not has_locked_segment)
            result["missing_h3_count"] = sum(1 for card in result["segments"] if card.get("h3_missing"))
        result["active_tasks"] = self._build_active_tasks(record, result, saved, context)
        if record.get("error_code") == "rollback_failed":
            result["state_unreadable"] = True
        can_retrieve = not (json_corrupt or result["state_unreadable"])
        result["state_unreadable"] |= billing_unreadable
        result["billing_complete"] = bool(billing_complete and not json_corrupt and not result["state_unreadable"])
        recovery_action, blocking_target = self._compute_recovery_action(
            record, result, saved, context, active_frame, can_retrieve=can_retrieve,
        )
        result["recovery_action"] = recovery_action
        result["blocking_target"] = blocking_target
        seg_edit_path = control.safe_inputs_child(out, "segment-edit.json")
        rw_path = control.safe_inputs_child(out, "prompt-rewrite.json")
        current_stamp = (
            segments.clip_version(seg_edit_path, out) if seg_edit_path is not None else None,
            segments.clip_version(rw_path, out) if rw_path is not None else None,
        )
        if current_stamp != context['pending_stamp']:
            return None
        return result

    @staticmethod
    def _path_stamp(path: Path):
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _compute_disk_summary(self, record: dict, *, check_legacy_untracked: bool = True) -> dict:
        out = Path(record["output_dir"])
        base = {k: v for k, v in record.items() if k not in ("pid", "lang", "progress_summary", "state_seeded")}
        req, req_bad = _load_validated_request(out, record)
        title = record.get("title") or _extract_job_title(req, out)
        frames_total, clips_total = _planned_totals(req)
        progress_bad = False
        if record["kind"] == "one":
            frames_total, clips_total = 0, 1
        elif frames_total == 0 and clips_total == 0:
            persisted = record.get("progress_summary") if isinstance(record.get("progress_summary"), dict) else {}
            frames_total, frames_bad = _safe_nonnegative_int(record.get("frames_total", persisted.get("frames_total", 0)))
            clips_total, clips_bad = _safe_nonnegative_int(record.get("clips_total", persisted.get("clips_total", 0)))
            progress_bad = frames_bad or clips_bad

        frames_done = 0
        clips_done = 0
        cost_cny = 0.0
        billing_complete = True
        dir_bad = req_bad or progress_bad
        dir_state = _probe_output_dir_state(out)
        out_exists = dir_state == "dir"
        if dir_state == "unreadable":
            dir_bad = True
        if out_exists:
            frames_dir = out / "frames"
            try:
                if control.is_reparse_or_symlink(frames_dir):
                    dir_bad = True
                else:
                    try:
                        fst = os.stat(frames_dir)
                    except (FileNotFoundError, NotADirectoryError):
                        fst = None
                    if fst is not None and stat.S_ISDIR(fst.st_mode):
                        frames_done = sum(
                            1 for p in frames_dir.iterdir()
                            if not p.name.startswith(".")
                            and p.suffix.lower() in ARTIFACT_TYPES
                            and not control.is_reparse_or_symlink(p)
                        )
            except OSError:
                dir_bad = True
            clips_dir = out / "clips"
            try:
                if control.is_reparse_or_symlink(clips_dir):
                    dir_bad = True
                else:
                    try:
                        cst = os.stat(clips_dir)
                    except (FileNotFoundError, NotADirectoryError):
                        cst = None
                    if cst is not None and stat.S_ISDIR(cst.st_mode):
                        clips_done = sum(
                            1 for p in clips_dir.iterdir()
                            if not p.name.startswith(".")
                            and p.suffix.lower() == ".mp4"
                            and not control.is_reparse_or_symlink(p)
                        )
            except OSError:
                dir_bad = True
            try:
                if record["kind"] == "one":
                    if control.is_reparse_or_symlink(out / "clip.mp4"):
                        dir_bad = True
                    elif _has_safe_one_clip(out):
                        clips_done = 1
            except OSError:
                dir_bad = True
            state_p = control.safe_output_child(out, "state.json")
            state, state_bad = _safe_read_state_json_dict(state_p) if state_p is not None else (None, True)
            state = state or {}
            cost_bad = bool(state_bad or dir_bad)
            if record["kind"] == "one":
                totals = dict(state)
                film.collapse_prior_billing(totals, segment=True)
                val, bad = _safe_finite_float(totals.get("cny"))
                cost_bad = cost_bad or bad
                cost_cny = round(val, 4)
                if record.get("demo"):
                    billing_complete = True
                else:
                    one_clip = _probe_nonempty_regular_file(out, "clip.mp4")
                    billing_complete = one_clip is not None and _record_billing_complete(
                        state, has_output=bool(state.get("file") or one_clip), segment=True,
                    )
            elif not record.get("demo"):
                raw_fr = state.get("frames")
                raw_sg = state.get("segs")
                if raw_fr is not None and not isinstance(raw_fr, dict):
                    cost_bad = True
                    raw_fr = {}
                if raw_sg is not None and not isinstance(raw_sg, dict):
                    cost_bad = True
                    raw_sg = {}
                fr = 0.0
                for r in (raw_fr or {}).values():
                    if isinstance(r, dict):
                        r = dict(r)
                        film.collapse_prior_billing(r)
                        val, bad = _safe_finite_float(r.get("cny"))
                        cost_bad = cost_bad or bad
                        fr += val
                vid = 0.0
                for r in (raw_sg or {}).values():
                    if isinstance(r, dict):
                        r = dict(r)
                        film.collapse_prior_billing(r, segment=True)
                        val, bad = _safe_finite_float(r.get("cny"))
                        cost_bad = cost_bad or bad
                        vid += val
                edit_complete, edit_frames, edit_video, _ = _pending_edit_billing(out, state)
                billing_complete = edit_complete and _film_billing_complete(out, raw_fr or {}, raw_sg or {})
                cost_cny, sum_ovf = _finalize_finite_sum(fr + vid + edit_frames + edit_video, 4)
                cost_bad = cost_bad or sum_ovf
            blocking_items, state_unreadable = unsettled_tasks(out, record["kind"], demo=record.get("demo"))
            state_unreadable = bool(state_unreadable or cost_bad)
            has_unsettled = bool(blocking_items)
            legacy_untracked = (
                check_legacy_untracked
                and record.get("status") in RESUMABLE_STATUSES
                and ("has_unsettled_tasks" not in record or "state_unreadable" not in record)
            )
            if (
                not state_unreadable
                and not record.get("demo")
                and (has_unsettled or record.get("has_unsettled_tasks") or record.get("state_unreadable") or legacy_untracked)
            ):
                if _missing_expected_state_file(
                    out,
                    record,
                    require_operation_files=bool(
                        record.get("state_unreadable")
                        or record.get("has_unsettled_tasks")
                        or (legacy_untracked and record.get("status") != "failed")
                    ),
                    require_staged_for_active_edit=bool(has_unsettled),
                ) is not None:
                    has_unsettled = bool(has_unsettled or record.get("has_unsettled_tasks"))
                    state_unreadable = True
        else:
            persisted = record.get("progress_summary") if isinstance(record.get("progress_summary"), dict) else {}
            frames_done, frames_bad = _safe_nonnegative_int(persisted.get("frames", persisted.get("frames_done", 0)))
            clips_done, clips_bad = _safe_nonnegative_int(persisted.get("clips", persisted.get("clips_done", 0)))
            dir_bad |= frames_bad or clips_bad
            cost_cny, cost_bad = _safe_finite_float(record.get("cost_cny"))
            billing_complete = record.get("billing_complete", bool(record.get("demo"))) is True
            has_unsettled = bool(record.get("has_unsettled_tasks", False))
            missing_flags = (
                not record.get("demo")
                and ("has_unsettled_tasks" not in record or "state_unreadable" not in record)
            )
            state_unreadable = bool(
                record.get("state_unreadable", False)
                or dir_bad
                or missing_flags
                or (not record.get("demo") and has_unsettled)
                or cost_bad
            )

        state_unreadable |= record.get("error_code") == "rollback_failed"
        warn, error, seq = self._saved_log_alert_totals(record) or (0, 0, 0)
        base.update(
            title=title,
            progress={"frames": frames_done, "frames_total": frames_total, "clips": clips_done, "clips_total": clips_total},
            cost_cny=cost_cny,
            billing_complete=billing_complete and not state_unreadable,
            has_unsettled_tasks=has_unsettled,
            state_unreadable=state_unreadable,
            log_alert_seq=seq,
            log_alert_counts={"warn": warn, "error": error},
        )
        return base

    def _active_stamp(self, record: dict):
        out = Path(record["output_dir"])
        seg_edit, _ = _safe_read_json_dict(out / "inputs" / "segment-edit.json")
        staged_stamp = None
        if isinstance(seg_edit, dict):
            staged_path = control.safe_staged_state_path(out, seg_edit.get("revision"))
            if staged_path is not None:
                staged_stamp = self._path_stamp(staged_path)
        return (
            record.get("status"),
            record.get("operation"),
            record.get("operation_id"),
            record.get("log_alert_seq"),
            self._path_stamp(out / "inputs" / "request.json"),
            self._path_stamp(out / "state.json"),
            self._path_stamp(out / "inputs" / "demo-frames.json"),
            self._path_stamp(out / "inputs" / "frame-edit.json"),
            self._path_stamp(out / "inputs" / "segment-edit.json"),
            staged_stamp,
            self._path_stamp(out / "clip.mp4"),
            self._path_stamp(out / "frames"),
            self._path_stamp(out / "clips"),
        )

    def _persisted_summary_from_record(self, record: dict) -> dict | None:
        if (
            record.get("status") not in SETTLED_STATUSES
            or "title" not in record
            or not isinstance(record.get("progress_summary"), dict)
            or "has_unsettled_tasks" not in record
            or ("billing_complete" not in record and not record.get("demo"))
        ):
            return None
        cost_cny, cost_bad = _safe_finite_float(record.get("cost_cny"))
        if cost_bad:
            return None
        prog = record["progress_summary"]
        progress = {}
        for field, raw in (
            ("frames", prog.get("frames", prog.get("frames_done", 0))),
            ("frames_total", prog.get("frames_total", record.get("frames_total", 0))),
            ("clips", prog.get("clips", prog.get("clips_done", 0))),
            ("clips_total", prog.get("clips_total", record.get("clips_total", 1 if record["kind"] == "one" else 0))),
        ):
            progress[field], bad = _safe_nonnegative_int(raw)
            if bad:
                return None
        base = {k: v for k, v in record.items() if k not in ("pid", "lang", "progress_summary", "state_seeded")}
        warn, error, seq = self._saved_log_alert_totals(record) or (0, 0, 0)
        base.update(
            title=record["title"],
            progress=progress,
            cost_cny=cost_cny,
            billing_complete=(record.get("billing_complete", bool(record.get("demo"))) is True
                              and not record.get("state_unreadable")),
            has_unsettled_tasks=bool(record.get("has_unsettled_tasks")),
            state_unreadable=bool(record.get("state_unreadable", False)),
            log_alert_seq=seq,
            log_alert_counts={"warn": warn, "error": error},
        )
        return base

    def summaries(self, limit=50):
        with self.lock:
            newest = sorted(
                self.records.values(),
                key=lambda record: (record["status"] in ACTIVE_STATUSES, record["created_at"]),
                reverse=True,
            )
            selected = [
                (dict(record), self._record_generation.get(record["id"], 1))
                for record in (newest[:limit] if limit else newest)
            ]
        now = time.monotonic()
        results = []
        for record, gen in selected:
            jid = record["id"]
            if record["status"] in SETTLED_STATUSES:
                persisted = self._persisted_summary_from_record(record)
                with self._summary_cache_lock:
                    cached = self._summary_cache.get(jid)
                if cached is not None and cached["gen"] == gen and (now - cached["ts"]) < SUMMARY_CACHE_TTL_SEC:
                    results.append(dict(cached["summary"]))
                    continue
                if persisted is not None:
                    with self.lock:
                        if jid in self.records and self._record_generation.get(jid) == gen:
                            with self._summary_cache_lock:
                                self._summary_cache[jid] = {"gen": gen, "ts": now, "stamp": None, "summary": persisted}
                    results.append(dict(persisted))
                    continue
                summary = self._compute_disk_summary(record)
                with self.lock:
                    if jid in self.records and self._record_generation.get(jid) == gen:
                        with self._summary_cache_lock:
                            self._summary_cache[jid] = {"gen": gen, "ts": now, "stamp": None, "summary": summary}
                results.append(dict(summary))
            else:
                stamp = self._active_stamp(record)
                with self._summary_cache_lock:
                    cached = self._summary_cache.get(jid)
                if cached is not None and cached["gen"] == gen and cached["stamp"] == stamp:
                    results.append(dict(cached["summary"]))
                    continue
                summary = self._compute_disk_summary(record)
                with self.lock:
                    if jid in self.records and self._record_generation.get(jid) == gen:
                        with self._summary_cache_lock:
                            self._summary_cache[jid] = {"gen": gen, "ts": now, "stamp": stamp, "summary": summary}
                results.append(dict(summary))
        return results

    def _release_uncleaned_worker_lock(self, identifier):
        if not identifier:
            return
        handle = self._uncleaned_worker_locks.pop(identifier, None)
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _record_owns_live_process(self, record, *, mutate_stale=True, _held_lock_dir=None):
        """Verified cross-platform process ownership check shared by available(), runtime guards, and delete()."""
        jid = record.get("id")
        if jid and jid in self.children:
            return True, record.get("pid") or jid
        if record.get("status") in ACTIVE_STATUSES:
            return True, record.get("pid") or jid
        pid = record.get("pid")
        out_dir = record.get("output_dir")
        cleanup_failed = bool(record.get("cleanup_failed"))
        uncleaned = self._uncleaned_children.get(jid) if jid else None
        uncleaned_lock = self._uncleaned_worker_locks.get(jid) if jid else None
        if not pid and not cleanup_failed and not out_dir and uncleaned is None and uncleaned_lock is None:
            return False, None
        reused = _pid_reused(pid, record.get("pid_identity"))
        if os.name != "nt":
            if uncleaned_lock is not None:
                child_alive = False
                if uncleaned is not None and callable(getattr(uncleaned, "poll", None)):
                    try:
                        child_alive = uncleaned.poll() is None
                    except OSError:
                        child_alive = True
                group_or_pid_alive = bool(
                    pid and not reused and (_posix_group_alive(pid) or (pid != os.getpid() and process_alive(pid)))
                )
                if child_alive or group_or_pid_alive:
                    return True, pid or jid
                self._release_uncleaned_worker_lock(jid)
        else:
            win_job = getattr(uncleaned, "windows_job", None) if uncleaned is not None else None
            if win_job is not None and callable(getattr(win_job, "has_active_processes", None)):
                if win_job.has_active_processes():
                    return True, pid or jid
            if uncleaned is not None and callable(getattr(uncleaned, "poll", None)):
                try:
                    if uncleaned.poll() is None:
                        return True, pid or jid
                except OSError:
                    return True, pid or jid
            if not reused and pid and pid != os.getpid() and process_alive(pid):
                return True, pid
            self._release_uncleaned_worker_lock(jid)
        skip_self_lock = False
        if _held_lock_dir is not None and out_dir and worker_locked is _DEFAULT_WORKER_LOCKED:
            try:
                skip_self_lock = os.path.normcase(os.path.abspath(os.fspath(out_dir))) == os.path.normcase(
                    os.path.abspath(os.fspath(_held_lock_dir))
                )
            except OSError:
                skip_self_lock = False
        if skip_self_lock:
            lock_state = "unlocked"
        elif worker_locked is _DEFAULT_WORKER_LOCKED:
            lock_state = probe_worker_lock(out_dir)
        else:
            lock_state = "held" if worker_locked(out_dir) else "unlocked"
        if lock_state == "held":
            return True, pid or jid
        if lock_state == "unreadable":
            is_archived_settled = (
                record.get("status") in SETTLED_STATUSES
                and (record.get("status") != "interrupted"
                     or ("has_unsettled_tasks" in record and "state_unreadable" in record))
                and not cleanup_failed
                and not record.get("stop_requested")
                and not pid
                and uncleaned is None
            )
            if not is_archived_settled:
                return True, pid or jid
        if os.name != "nt":
            if pid and (cleanup_failed or record.get("status") == "interrupted") and not reused and _posix_group_alive(pid):
                return True, pid or jid
            skip_pid_probe = (
                record.get("status") in ("interrupted", "stopped", "paused")
                or (cleanup_failed and out_dir and (Path(out_dir) / "inputs" / "worker.lock").exists())
            )
            if not skip_pid_probe and not reused and pid and pid != os.getpid() and process_alive(pid):
                return True, pid
        if mutate_stale:
            if jid and jid in self._uncleaned_children:
                popped = self._uncleaned_children.pop(jid, None)
                win_job = getattr(popped, "windows_job", None) if popped is not None else None
                if win_job is not None and getattr(win_job, "handle", None) is not None:
                    try:
                        win_job.close_handle()
                    except OSError:
                        pass
            changed = "orphan_lock_unkeyed" in record
            record.pop("orphan_lock_unkeyed", None)
            popped_pid = False
            if "pid" in record:
                record.pop("pid", None)
                changed = True
                popped_pid = True
            if "pid_identity" in record:
                record.pop("pid_identity", None)
                changed = True
            if cleanup_failed:
                record["cleanup_failed"] = False
                record["cleanup_resolved"] = True
                for stale_key in ("progress_summary", "cost_cny", "billing_complete"):
                    record.pop(stale_key, None)
                if out_dir:
                    self._restore_drain_operation_if_needed(
                        Path(out_dir), record, persist_record=(self.save if record.get("id") else None)
                    )
                self._persist_settled_summary_fields(record, require_state_file=True)
                changed = True
            elif (popped_pid or record.get("status") == "interrupted") and (
                "has_unsettled_tasks" not in record or "state_unreadable" not in record
            ):
                if out_dir and record.get("status") != "stopping":
                    self._restore_drain_operation_if_needed(
                        Path(out_dir), record, persist_record=(self.save if record.get("id") else None)
                    )
                self._persist_settled_summary_fields(record, require_state_file=True)
                changed = True
            if changed and jid:
                self.save(record)
                self._record_generation[jid] = self._record_generation.get(jid, 0) + 1
                self.invalidate_summary_cache(jid)
        return False, None

    def has_active_work(self):
        with self.lock:
            for jid in self.children:
                rec = self.records.get(jid)
                if rec is None or not rec.get("demo"):
                    return True
            for record in self.records.values():
                if record.get("demo"):
                    continue
                owned, _ = self._record_owns_live_process(record, mutate_stale=False)
                if owned:
                    return True
            return False

    def has_active_video_work(self):
        with self.lock:
            for jid in self.children:
                rec = self.records.get(jid)
                if rec is None or (not rec.get("demo") and rec.get("operation", "pipeline") in ("pipeline", "segment")):
                    return True
            for record in self.records.values():
                if record.get("demo") or record.get("operation", "pipeline") not in ("pipeline", "segment"):
                    continue
                owned, _ = self._record_owns_live_process(record, mutate_stale=False)
                if owned:
                    return True
            return False

    def is_probing_launch(self):
        with self.lock:
            return bool(self._probing_launch)

    def available(self, *, _allow_probing=False, _held_lock_dir=None):
        if (
            self.closing
            or (self._probing_launch and not _allow_probing)
            or self.children
            or any(r["status"] in ACTIVE_STATUSES for r in self.records.values())
        ):
            raise InputError("busy")
        for record in self.records.values():
            owned, owner_id = self._record_owns_live_process(record, mutate_stale=True, _held_lock_dir=_held_lock_dir)
            if owned:
                raise InputError("alive", pid=owner_id)

    def _check_not_busy(self, *, _allow_probing=False):
        if (
            self.closing
            or (self._probing_launch and not _allow_probing)
            or self.children
            or any(r["status"] in ACTIVE_STATUSES for r in self.records.values())
        ):
            raise InputError("busy")

    def _acquire_job_posix_lock(self, record, *, error_code="resume"):
        """Acquire exclusive POSIX worker.lock on record's output_dir before mutating disk state.

        Fails closed on BlockingIOError (InputError('alive')) and any OSError (symlink/FIFO/EACCES).
        """
        if worker_locked is not _DEFAULT_WORKER_LOCKED:
            return None, None
        out_raw = record.get("output_dir")
        if not out_raw:
            return None, None
        out0 = Path(out_raw)
        out_state = _probe_output_dir_state(out0)
        if out_state == "missing":
            return None, None
        if out_state == "unreadable":
            raise InputError(error_code)
        inputs_state = _probe_output_dir_state(out0 / "inputs")
        if inputs_state == "missing":
            return None, None
        if inputs_state == "unreadable":
            raise InputError(error_code)
        if self._uncleaned_worker_locks:
            try:
                target_norm = os.path.normcase(os.path.abspath(os.fspath(out0)))
            except OSError:
                target_norm = None
            for other_id in list(self._uncleaned_worker_locks):
                other_rec = self.records.get(other_id)
                if other_rec is None:
                    self._release_uncleaned_worker_lock(other_id)
                    continue
                other_out = other_rec.get("output_dir")
                same_dir = other_id == record.get("id")
                if not same_dir and target_norm is not None and other_out:
                    try:
                        same_dir = os.path.normcase(os.path.abspath(os.fspath(other_out))) == target_norm
                    except OSError:
                        same_dir = False
                if same_dir:
                    owned, owner_id = self._record_owns_live_process(other_rec, mutate_stale=True)
                    if owned:
                        raise InputError("alive", pid=owner_id)
        try:
            handle = _acquire_posix_worker_lock(out0)
        except BlockingIOError as exc:
            raise InputError("alive", pid=record.get("pid") or record.get("id")) from exc
        except OSError as exc:
            raise InputError(error_code) from exc
        return handle, out0

    def _probe_before_video_launch(self, probe_request, env):
        """Run before_video_launch outside self.lock while _probing_launch is reserved.
        Re-probes at most once if /api/config changed video settings mid-probe."""
        current_env = env
        for attempt in range(2):
            self.before_video_launch(probe_request, current_env)
            if self.env_provider is None:
                return current_env
            with self.lock:
                live_env = dict(self.env_provider())
            if _video_env_signature(live_env) == _video_env_signature(current_env):
                return current_env
            if attempt == 1:
                raise InputError("busy")
            try:
                preflight(probe_request, live_env)
            except OSError as exc:
                raise InputError("resume") from exc
            current_env = live_env
        return current_env

    def _refresh_env_under_lock(self, probe_request, env):
        """Re-check live env under self.lock after probing so /api/config cannot race with launch."""
        if self.env_provider is None:
            return env
        live_env = dict(self.env_provider())
        if _video_env_signature(live_env) != _video_env_signature(env):
            raise InputError("busy")
        if live_env != env:
            try:
                preflight(probe_request, live_env)
            except OSError as exc:
                raise InputError("resume") from exc
        return live_env

    def create(self, payload, env, lang):
        clean_payload = (
            {k: v for k, v in payload.items() if k not in _INTERNAL_REQUEST_KEYS}
            if isinstance(payload, dict)
            else payload
        )
        snapshot = None
        if isinstance(clean_payload, dict) and clean_payload.get("kind") == "film" and isinstance(clean_payload.get("film"), dict):
            shots = clean_payload["film"].get("shots")
            oversized = isinstance(shots, list) and len(shots) > max(2000, config.max_shots() * 2)
            if not oversized and env.get("H3_SKIP_PREFLIGHT", "").strip() != "1":
                snapshot = inspect_automatic(clean_payload["film"], env)
        request = validate(clean_payload, self.root, allow_missing_images=False)
        if request["operation"] == "frame":
            raise InputError("frame_operation")
        if request["operation"] in ("segment", "assemble", "rewrite_segment", "rewrite_prompts"):
            raise InputError("segment_operation")
        if request["kind"] == "film":
            # Creation always stops after frames. Only the reviewed continuation can generate a film.
            request["operation"] = "frames"
        for internal_key in _INTERNAL_REQUEST_KEYS:
            request.pop(internal_key, None)
        preflight(request, env)
        probe_request = {**request, "lang": lang}

        def _commit(launch_env):
            identifier = uuid.uuid4().hex[:12]
            allocated_output = bool(request.get("output_root") and not request["output_dir"])
            if allocated_output:
                output = create_output_directory(request["output_root"], self.root, self.storage)
            else:
                output = Path(request["output_dir"]).expanduser() if request["output_dir"] else self.root / "jobs" / ("demo" if request["demo"] else "web") / identifier
            output = (output if output.is_absolute() else self.root / output).resolve()
            if _output_paths_overlap(output, self.storage):
                if allocated_output:
                    try:
                        output.rmdir()
                    except OSError:
                        pass
                raise InputError("output_reserved", path=str(output))
            for existing in self.records.values():
                existing_output = existing.get("output_dir")
                if existing_output and _output_paths_overlap(output, Path(existing_output)):
                    if allocated_output:
                        try:
                            output.rmdir()
                        except OSError:
                            pass
                    raise InputError("output", path=str(output))
            if output.exists() and (not output.is_dir() or any(output.iterdir())):
                raise InputError("output", path=str(output))
            request.update(output_dir=str(output), lang=lang)
            _validate_request_json_size(request, reserve_headroom=True)
            output.mkdir(parents=True, exist_ok=True)
            (output / "inputs").mkdir()
            write_json(output / "inputs" / "request.json", request)
            if not request["demo"]:
                write_json(output / "state.json", {"frames": {}, "segs": {}} if request["kind"] == "film" else {})
            if request["kind"] == "film":
                write_json(output / "inputs" / "film.json", request["film"])
                if snapshot is not None:
                    write_json(output / "inputs" / "preflight.json", snapshot)
            else:
                (output / "inputs" / "prompt.txt").write_text(request["prompt"], encoding="utf-8")
            frames_total, clips_total = _planned_totals(request)
            title = _extract_job_title(request, output)
            record = {
                "id": identifier, "kind": request["kind"], "demo": request["demo"], "output_dir": str(output),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "status": "queued", "error": None, "lang": lang,
                "operation": request["operation"], "operation_id": uuid.uuid4().hex,
                "title": title, "frames_total": frames_total, "clips_total": clips_total,
                "log_alert_seq": 0, "log_alert_counts": {"warn": 0, "error": 0},
            }
            if not request["demo"]:
                record["state_seeded"] = True
            self.save(record)
            self.records[identifier] = record
            self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
            self.invalidate_summary_cache(identifier)
            self.launch(record, request, launch_env)
            return self.snapshot(identifier)

        probing = False
        try:
            with self.lock:
                self.available()
                if self.env_provider is not None:
                    live_env = dict(self.env_provider())
                    if live_env != env:
                        preflight(request, live_env)
                        env = live_env
                if self.before_video_launch is not None and not request["demo"] and request["kind"] == "one":
                    self._probing_launch = True
                    probing = True
                else:
                    return _commit(env)
            env = self._probe_before_video_launch(probe_request, env)
            with self.lock:
                self.available(_allow_probing=True)
                env = self._refresh_env_under_lock(probe_request, env)
                return _commit(env)
        finally:
            if probing:
                with self.lock:
                    self._probing_launch = False

    def edit_frame(self, identifier, key, prompt, env, character_reference_paths=None):
        from h3ref import frames
        from . import segments
        from .inputs import array, invalid, text, verify_image
        from .storyboard import can_edit_frames, frame_edit_task_pending, frame_records, plan, read_json, unsubmitted_frame_pending
        with self.lock:
            self._check_not_busy()
            record = self.find(identifier)
            if record["kind"] != "film" or record["status"] not in SETTLED_STATUSES:
                raise InputError("frame_operation")
            lock_handle, held_dir = self._acquire_job_posix_lock(record, error_code="frame_operation")
            lock_handed_off = False
            try:
                self.available(_held_lock_dir=held_dir)
                snapshot = self.snapshot(identifier, include_logs=False, _held_lock_dir=held_dir)
                if snapshot.get("state_unreadable"):
                    raise InputError("frame_operation")
                out = Path(record["output_dir"])
                request, req_bad = _load_validated_request(out, record)
                if req_bad or request is None:
                    raise InputError("frame_operation")
                if not can_edit_frames(request, record["status"]):
                    raise InputError("frame_operation")
                try:
                    script, planned_segments, _, descriptions = plan(request, check_images=False, enforce_limit=not request.get("demo"))
                    description = next((item for item in descriptions if item["key"] == key), None)
                except (SystemExit, FilmValidationError) as exc:
                    raise InputError("film_invalid", detail=str(exc)) from exc
                pending_frame, fe_bad = _safe_read_json_dict(out / "inputs" / "frame-edit.json")
                if fe_bad:
                    raise InputError("frame_operation")
                active_pending = pending_frame if pending_frame and not pending_frame.get("applied") else {}
                if active_pending.get("downloaded"):
                    raise InputError("frame_operation")
                if active_pending.get("submission_unknown") and not active_pending.get("task"):
                    raise InputError("frame_submission_unknown", path=str(out / "inputs" / "frame-edit.json"))
                if frame_edit_task_pending(active_pending):
                    raise InputError("frame_task_pending", task=active_pending["task"])
                if active_pending and not request.get("demo"):
                    _require_discardable_frame_edit(out, active_pending, "frame_operation")
                previous = frame_records(request).get(key, {})
                if not isinstance(previous, dict):
                    raise InputError("frame_operation")
                if previous.get("submission_unknown") and not previous.get("task"):
                    raise InputError("frame_submission_unknown", path=str(out / "state.json"))
                if frames.task_pending(previous):
                    raise InputError("frame_task_pending", task=previous["task"])
                pending_for_key = active_pending if active_pending.get("key") == key else {}
                has_frame_failure = bool(
                    previous.get("error") or previous.get("moderation_error")
                    or pending_for_key.get("error") or pending_for_key.get("moderation_error")
                    or pending_for_key.get("submission_unlocked")
                    or unsubmitted_frame_pending(pending_for_key)
                )
                if record["status"] != "succeeded" and request.get("operation") in ("frames", "frame") and not has_frame_failure:
                    raise InputError("frame_operation")
                if not description or not (Path(description["path"]).is_file() or has_frame_failure):
                    raise InputError("not_found", value=key)
                seg_context = segments.read_context({"output_dir": str(out)})
                seg_locked = segments.pending_edit_locked(request, seg_context)
                if seg_context.get("state_unreadable") or seg_context.get("staged_bad"):
                    raise InputError("frame_operation")
                if seg_locked:
                    raise InputError("segment_locked", number=seg_context["pending"]["number"])
                affected = ({description["segment"]} if request["frames"] == "shot"
                            else {s["idx"] + 1 for s in planned_segments if s["idx"] + 1 >= description["segment"]})
                for seg_num in sorted(affected):
                    pending_seg, staged_seg = segments.attempt_record(request, seg_context, seg_num)
                    seg_rec = seg_context["records"].get(str(seg_num - 1), {})
                    if segments.segment_mutation_locked(out, seg_num, seg_rec, pending_seg, staged_seg, demo=request.get("demo")):
                        raise InputError("segment_locked", number=seg_num)
                prompt = text(frames.without_anchor_reference(text(prompt, "prompt")), "prompt")
                moderation_prompt = (pending_for_key.get("prompt") if pending_for_key.get("moderation_error")
                                     else (previous.get("failed_prompt") or previous.get("prompt", "")) if previous.get("moderation_error") else None)
                if moderation_prompt is not None and prompt == frames.without_anchor_reference(moderation_prompt).strip():
                    raise InputError("frame_prompt_unchanged")
                current_characters = [r["path"] for r in description["references"] if r["kind"] == "character"]
                characters = current_characters if character_reference_paths is None else array(character_reference_paths, "character_reference_paths")
                allowed = {Path(c["picture"]).resolve() for c in script.get("cast") or []}
                characters = [str(Path(text(p, "character_reference_paths")).resolve()) for p in characters]
                if len(characters) != len(set(characters)):
                    invalid("character_reference_paths", characters, "choice")
                for path in map(Path, characters):
                    if path not in allowed:
                        invalid("character_reference_paths", str(path), "choice")
                reference_paths = [r["path"] for r in description["references"] if r["kind"] == "board"] + characters
                if len(reference_paths) > config.MAX_IMAGES:
                    raise InputError("too_many_references", count=len(reference_paths), limit=config.MAX_IMAGES)
                for path in map(Path, reference_paths):
                    if not path.is_file():
                        raise InputError("missing_image", path=str(path))
                    verify_image(path)
                request.update(operation="frame")
                request.pop("drain_only", None)
                request.pop("drain_no_assemble", None)
                request.pop("_restore_operation", None)
                request.pop("_reconciled_segs", None)
                request.pop("_segment_preparation", None)
                for field in ("redo", "reset_applied", "reset_skipped_segments", "segment", "segment_revision", "rewrite_scope"):
                    request.pop(field, None)
                pending = {"key": key, "prompt": prompt, "revision": uuid.uuid4().hex,
                           "character_reference_paths": characters, "reference_paths": reference_paths,
                           "previous": previous, "task": None, "applied": False}
                _validate_projected_frame_storage_size(out, prompt, demo=bool(request.get("demo")))
                _validate_json_payload_size(pending, field="prompt", max_bytes=_edit_json_max_bytes())
                _validate_request_json_size(request)
                preflight(request, env)
                if lock_handle is not None:
                    self._pending_worker_locks[identifier] = lock_handle
                    lock_handle = None
                    lock_handed_off = True
                with self._rollback_companion_files(
                    out, record, ("frame-edit.json", "prompt-rewrite.json"), include_state=True
                ):
                    active_key = active_pending.get("key")
                    if _valid_frame_key(active_key):
                        if active_pending.get("task_failed") or active_pending.get("moderation_error"):
                            if not request.get("demo"):
                                from h3ref import film
                                from .storyboard import save_frame_failure
                                mod_err = active_pending.get("moderation_error")
                                err_text = active_pending.get("error") or (
                                    str(frames.ContentPolicyError(mod_err)) if mod_err
                                    else message("frame_task_failed", _job_locale(record, request), task=active_pending.get("task"), reason="")
                                )
                                save_frame_failure(request, {**active_pending, "prompt": active_pending.get("prompt", "")}, err_text, mod_err)
                                if active_key == key:
                                    live = frame_records(request)[key]
                                    film.clear_prior_billing(pending["previous"])
                                    for field in ("cny", "prior_cny", "billing_complete", "prior_billing_complete",
                                                  "billed_task", "billed_edit_revision", "unconfirmed_billing", "file", "task"):
                                        if field in live:
                                            pending["previous"][field] = live[field]
                                        else:
                                            pending["previous"].pop(field, None)
                                    _validate_json_payload_size(pending, field="prompt", max_bytes=_edit_json_max_bytes())
                        elif (not request.get("demo") and active_key != key
                              and (active_pending.get("error") or active_pending.get("submission_unlocked"))
                              and not active_pending.get("task")):
                            prev_other = active_pending.get("previous") or {}
                            has_valid_other = (
                                control.has_nonempty_regular_file(out, f"frames/{active_key}.png")
                                and not prev_other.get("error") and not prev_other.get("moderation_error")
                            )
                            if not has_valid_other:
                                _save_discarded_frame_error(
                                    out, active_pending,
                                    active_pending.get("error") or message("frame_submission_unlocked", _job_locale(record, request)),
                                )
                    segments.reconcile_pending_prompt_rewrite(out, request, archive_single_except=0, clear_all=True)
                    return self.restart(record, request, env, staged_frame_edit=pending)
            finally:
                if lock_handed_off:
                    lock_handle = self._pending_worker_locks.pop(identifier, None)
                if lock_handle is not None:
                    try:
                        lock_handle.close()
                    except OSError:
                        pass

    def unlock_frame(self, identifier, key, unlock_token=None):
        from .storyboard import frame_unlock_token, plan

        with self.lock:
            self._check_not_busy()
            record = self.find(identifier)
            if record["kind"] != "film" or record["status"] not in SETTLED_STATUSES:
                raise InputError("frame_operation")
            lock_handle, held_dir = self._acquire_job_posix_lock(record, error_code="frame_operation")
            try:
                self.available(_held_lock_dir=held_dir)
                snapshot = self.snapshot(identifier, include_logs=False, _held_lock_dir=held_dir)
                if snapshot.get("state_unreadable"):
                    raise InputError("frame_operation")
                out = Path(record["output_dir"])
                request, req_bad = _load_validated_request(out, record)
                if req_bad or request is None:
                    raise InputError("frame_operation")
                if request["demo"]:
                    raise InputError("frame_not_submission_unknown", frame=key)
                pending_path = control.safe_inputs_child(out, "frame-edit.json")
                state_path = control.safe_output_child(out, "state.json")
                if pending_path is None or state_path is None:
                    raise InputError("frame_operation")
                pending_frame, pending_bad = _safe_read_json_dict(pending_path)
                state, state_bad = _safe_read_state_json_dict(state_path)
                frame_records = (state or {}).get("frames")
                if pending_bad or state_bad or state is None or (
                    frame_records is not None and (
                        not isinstance(frame_records, dict)
                        or any(not isinstance(value, dict) for value in frame_records.values())
                    )
                ):
                    raise InputError("frame_operation")
                frame_records = frame_records or {}
                _, _, _, descriptions = plan(request, check_images=False, records=frame_records)
                if not any(item["key"] == key for item in descriptions):
                    raise InputError("not_found", value=key)
                active_pending = pending_frame if pending_frame and not pending_frame.get("applied") else {}
                pending_unknown = bool(
                    active_pending.get("key") == key
                    and active_pending.get("submission_unknown")
                    and not active_pending.get("task")
                )
                previous = frame_records.get(key, {})
                state_unknown = bool(previous.get("submission_unknown") and not previous.get("task"))
                if not pending_unknown and not state_unknown:
                    raise InputError("frame_not_submission_unknown", frame=key)
                expected_token = frame_unlock_token(key, state_record=previous, pending_record=active_pending)
                if not unlock_token or unlock_token != expected_token:
                    raise InputError("frame_unlock_stale", frame=key)
                lang = _job_locale(record, request if isinstance(request, dict) else {})
                fallback_error = message("frame_submission_unlocked", lang)
                pending_bytes = state_bytes = None
                if pending_unknown:
                    updated_pending = {**active_pending, "submission_unknown": False,
                                       "submission_attempt": None, "submission_unlocked": True}
                    if not updated_pending.get("error") and not updated_pending.get("moderation_error"):
                        updated_pending["error"] = fallback_error
                    pending_bytes = _validate_json_payload_size(updated_pending, field="frame")
                if state_unknown:
                    updates = {**previous, "submission_unknown": False, "submission_attempt": None}
                    try:
                        has_live_frame = control.require_nonempty_regular_file(out, f"frames/{key}.png")
                    except OSError:
                        has_live_frame = True
                    if (not previous.get("error") and not previous.get("moderation_error")
                            and not has_live_frame):
                        updates["error"] = fallback_error
                    film.collapse_prior_billing(updates, has_output=has_live_frame)
                    frame_records[key] = updates
                    state_bytes = _validate_json_payload_size(
                        state, field="frame", max_bytes=control.effective_state_json_max_bytes()
                    )
                log_fd = self._open_safe_log_fd(identifier, for_append=True)
                if log_fd is not None:
                    os.close(log_fd)
                # If the second write fails the batch record remains submission-unknown,
                # while the edited frame still requires an explicit regeneration.
                if pending_bytes is not None:
                    control.atomic_write_bytes_safe(pending_path, pending_bytes)
                if state_bytes is not None:
                    control.atomic_write_bytes_safe(state_path, state_bytes)
                self.append_job_log(identifier, message("frame_submission_unlocked_log", lang, frame=key) + "\n", record=record)
                self._persist_settled_summary_fields(record, require_state_file=True)
                self.save(record)
                self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                self.invalidate_summary_cache(identifier)
                try:
                    return self.snapshot(identifier, _held_lock_dir=held_dir)
                except (JobLogUnsafeError, OSError):
                    return self.snapshot(identifier, include_logs=False, _held_lock_dir=held_dir)
            finally:
                if lock_handle is not None:
                    lock_handle.close()

    def continue_film(self, identifier, env, confirmation=None):
        from . import segments
        from .storyboard import frame_edit_task_pending, read_json, review_state

        def _prepare_continue(check_env, *, allow_probing=False, held_lock_dir=None):
            self.available(_allow_probing=allow_probing, _held_lock_dir=held_lock_dir)
            record = self.find(identifier)
            snapshot = self.snapshot(identifier, include_logs=False, _held_lock_dir=held_lock_dir)
            if snapshot.get("state_unreadable") or not isinstance(snapshot.get("review"), dict) or not snapshot["can_continue"]:
                raise InputError("continue_operation")
            out = Path(record["output_dir"])
            request, req_bad = _load_validated_request(out, record)
            if req_bad or request is None:
                raise InputError("continue_operation")
            pending_frame, fe_bad = _safe_read_json_dict(out / "inputs" / "frame-edit.json")
            if fe_bad:
                raise InputError("continue_operation")
            active_frame = pending_frame if pending_frame and not pending_frame.get("applied") else {}
            if active_frame.get("submission_unknown") and not active_frame.get("task"):
                raise InputError("frame_submission_unknown", path=str(out / "inputs" / "frame-edit.json"))
            if frame_edit_task_pending(active_frame):
                raise InputError("frame_task_pending", task=active_frame["task"])
            seg_context = segments.read_context({"output_dir": str(out)})
            if seg_context.get("state_unreadable"):
                raise InputError("continue_operation")
            seg_pending = seg_context["pending"]
            if seg_pending and not seg_pending.get("applied"):
                pend_seg, pending_staged = segments.attempt_record(request, seg_context, seg_pending.get("number"))
                if seg_context.get("state_unreadable"):
                    raise InputError("continue_operation")
                if (segments.pending_edit_locked(request, seg_context)
                        or segments.segment_mutation_locked(
                            out, seg_pending["number"], {}, pend_seg, pending_staged, demo=request.get("demo"),
                        )):
                    raise InputError("segment_locked", number=seg_pending.get("number"))
            dirty = review_state(out).get("dirty_segments", [])
            affected = set()
            if dirty:
                total_segs = len(snapshot["review"]["plan"]["segments"])
                affected = (set(dirty) if request["frames"] == "shot"
                            else {num for num in range(1, total_segs + 1) if any(num >= d for d in dirty)})
                for seg_num in sorted(affected):
                    pending_seg, staged_seg = segments.attempt_record(request, seg_context, seg_num)
                    seg_rec = seg_context["records"].get(str(seg_num - 1), {})
                    if segments.segment_mutation_locked(out, seg_num, seg_rec, pending_seg, staged_seg, demo=request.get("demo")):
                        raise InputError("segment_locked", number=seg_num)
            if confirmation:
                if confirmation.get("approved") is not True:
                    raise InputError("review_request")
                if confirmation.get("review_version") != snapshot["review"]["version"] or not snapshot["review"]["ready"]:
                    raise InputError("review_changed")
            elif not snapshot["review"]["complete"]:
                raise InputError("review_required")
            request.update(operation="pipeline", redo=review_state(out).get("dirty_segments", []), reset_applied=False)
            request.pop("reset_skipped_segments", None)
            request.pop("drain_only", None)
            request.pop("drain_no_assemble", None)
            request.pop("_restore_operation", None)
            request.pop("_reconciled_segs", None)
            request.pop("_segment_preparation", None)
            reconciled_segs = None
            seg_changed = False
            if seg_pending and not seg_pending.get("applied"):
                in_affected = seg_pending.get("number") in affected
                reconciled_segs, seg_changed, _ = segments.preview_reconciled_segments(out, keep_pending=not in_affected, supersede=in_affected, demo=request.get("demo"))
            try:
                reconciled_segs, rw_changed, _ = segments.preview_reconciled_prompt_rewrite(
                    out, request, base_records=reconciled_segs, archive_single_except=0, redo_numbers=affected,
                )
            except OSError as exc:
                raise InputError("continue_operation") from exc
            if seg_changed or rw_changed:
                request["_reconciled_segs"] = reconciled_segs
            probe_req = dict(request)
            try:
                preflight(request, check_env)
            except OSError as exc:
                raise InputError("continue_operation") from exc
            finally:
                request.pop("_reconciled_segs", None)
            _validate_request_json_size(request)
            return record, snapshot, out, request, seg_pending, affected, probe_req

        def _commit_continue(record, snapshot, out, request, seg_pending, affected, launch_env, *, lock_handle=None):
            if lock_handle is not None:
                self._pending_worker_locks[identifier] = lock_handle
            try:
                with self._rollback_companion_files(
                    out, record, ("review.json", "segment-edit.json", "prompt-rewrite.json"), include_state=True
                ):
                    if confirmation:
                        review = review_state(out)
                        review["confirmed_version"] = snapshot["review"]["version"]
                        write_json(out / "inputs" / "review.json", review)
                    unlink_inputs = ()
                    if seg_pending and not seg_pending.get("applied"):
                        in_affected = seg_pending.get("number") in affected
                        if segments.reconcile_pending_segment(out, keep_pending=not in_affected, supersede=in_affected, defer_unlink=True, demo=request.get("demo")):
                            unlink_inputs = ("segment-edit.json",)
                    segments.reconcile_pending_prompt_rewrite(out, request, archive_single_except=0, clear_all=True, redo_numbers=affected)
                    return self.restart(record, request, launch_env, unlink_inputs=unlink_inputs)
            finally:
                leftover = self._pending_worker_locks.pop(identifier, None)
                if leftover is not None:
                    try:
                        leftover.close()
                    except OSError:
                        pass

        def _try_acquire_continue_lock(*, allow_probing=False):
            self._check_not_busy(_allow_probing=allow_probing)
            rec0 = self.find(identifier)
            return self._acquire_job_posix_lock(rec0, error_code="continue_operation")

        probing = False
        try:
            with self.lock:
                if self.env_provider is not None:
                    env = dict(self.env_provider())
                lock_handle, held_dir = _try_acquire_continue_lock()
                try:
                    record, snapshot, out, request, seg_pending, affected, probe_request = _prepare_continue(env, held_lock_dir=held_dir)
                    if self.before_video_launch is not None and not request["demo"]:
                        if lock_handle is not None:
                            lock_handle.close()
                            lock_handle = None
                        self._probing_launch = True
                        probing = True
                    else:
                        handed = lock_handle
                        lock_handle = None
                        return _commit_continue(record, snapshot, out, request, seg_pending, affected, env, lock_handle=handed)
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
            env = self._probe_before_video_launch(probe_request, env)
            with self.lock:
                env = self._refresh_env_under_lock(probe_request, env)
                lock_handle, held_dir = _try_acquire_continue_lock(allow_probing=True)
                try:
                    record, snapshot, out, request, seg_pending, affected, _ = _prepare_continue(env, allow_probing=True, held_lock_dir=held_dir)
                    handed = lock_handle
                    lock_handle = None
                    return _commit_continue(record, snapshot, out, request, seg_pending, affected, env, lock_handle=handed)
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
        finally:
            if probing:
                with self.lock:
                    self._probing_launch = False

    @contextmanager
    def _rollback_companion_files(
        self,
        out_dir: Path,
        record: dict,
        input_names: tuple[str, ...],
        *,
        include_state: bool = True,
        created_staged_revs: list[str] | None = None,
    ):
        """Restore companion files if pre-restart changes fail before the new operation commits."""
        prior_op_id = record.get("operation_id")
        snapshots: list[tuple[Path, str, bytes | None]] = []
        prompts_dir = out_dir / "prompts"
        inputs_dir = out_dir / "inputs"
        original_prompts = None
        prompts_listed = False

        def _capture(parent: Path, name: str, max_bytes: int) -> None:
            try:
                _, raw = control.safe_read_child_bytes(parent, name, max_bytes=max_bytes)
            except OSError:
                if parent == prompts_dir:
                    return
                raise
            if parent != prompts_dir or raw is not None:
                snapshots.append((parent, name, raw))

        def _prompt_names() -> set[str] | None:
            try:
                return {name for name in control.safe_list_children(prompts_dir)
                        if re.fullmatch(r"seg\d+\.(?:zh|h3)\.txt", name)}
            except FileNotFoundError:
                return None

        def _warn(name: str, exc: OSError) -> None:
            line = f"[WARN] Failed to roll back {name} after restart error: {type(exc).__name__}: {exc}"
            try:
                self.append_job_log(record["id"], line + "\n", record=record)
            except (OSError, JobLogUnsafeError):
                print(line, file=sys.stderr)

        def _restore(parent: Path, name: str, raw: bytes | None) -> bool:
            try:
                if raw is None:
                    control.safe_unlink_child(parent, name)
                else:
                    control.atomic_write_bytes_safe(parent / name, raw)
            except OSError as exc:
                _warn(name, exc)
                return False
            return True

        if include_state:
            _capture(out_dir, "state.json", control.effective_state_json_max_bytes())
            try:
                original_prompts = _prompt_names()
                prompts_listed = True
            except OSError:
                pass  # Without an original listing, we cannot identify newly created prompts.
            for name in sorted(original_prompts or ()):
                _capture(prompts_dir, name, control.SAFE_JSON_MAX_BYTES)
        for name in input_names:
            _capture(inputs_dir, name, control.SAFE_JSON_MAX_BYTES)
        try:
            yield
        except BaseException:
            if record.get("operation_id") == prior_op_id:
                inputs_restored = True
                segment_restored = False
                for parent, name, raw in snapshots:
                    if parent == inputs_dir:
                        restored = _restore(parent, name, raw)
                        inputs_restored &= restored
                        if name == "segment-edit.json":
                            segment_restored = restored
                try:
                    if inputs_dir.is_dir():
                        control.fsync_directory(inputs_dir)
                except OSError as exc:
                    _warn("inputs", exc)
                    inputs_restored = segment_restored = False
                restored_all = inputs_restored
                if inputs_restored and original_prompts is not None:
                    try:
                        control.safe_mkdir_child(out_dir, "prompts")
                    except OSError as exc:
                        _warn("prompts", exc)
                        restored_all = False
                if inputs_restored:
                    for parent, name, raw in snapshots:
                        if parent != inputs_dir:
                            restored_all &= _restore(parent, name, raw)
                if inputs_restored and prompts_listed:
                    try:
                        new_prompts = (_prompt_names() or set()) - (original_prompts or set())
                    except OSError as exc:
                        _warn("prompts", exc)
                        restored_all = False
                    else:
                        for name in sorted(new_prompts):
                            restored_all &= _restore(prompts_dir, name, None)
                if segment_restored:
                    for rev in (created_staged_revs or ()):
                        staged_dir = control.safe_staged_dir(out_dir, rev)
                        if staged_dir is not None and staged_dir.is_dir():
                            shutil.rmtree(staged_dir, ignore_errors=True)
                if not restored_all:
                    identifier = record["id"]
                    record.update(state_unreadable=True, billing_complete=False, error_code="rollback_failed")
                    self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                    self.invalidate_summary_cache(identifier)
                    try:
                        self.save(record)
                    except OSError as exc:
                        _warn(identifier, exc)
            raise

    def restart(self, record, request, env, *, unlink_inputs: tuple[str, ...] = (), staged_frame_edit=None):
        pinned, req_bad = _validate_and_pin_request(request, record, check_operation=False)
        if req_bad or pinned is None:
            raise InputError("job_prefill_corrupt", detail="request.json does not match job record")
        request = pinned
        op_name = request.get("operation") or "pipeline"
        if "operation" not in request:
            request = {**request, "operation": op_name}
        _validate_request_json_size(request)
        out_dir = Path(record["output_dir"])
        safe_req = control.safe_inputs_child(out_dir, "request.json")
        if safe_req is None:
            raise OSError("Unsafe request.json path")
        prior_req_existed, prior_req_bytes = control.safe_read_child_bytes(
            out_dir / "inputs", "request.json", max_bytes=control.SAFE_JSON_MAX_BYTES,
        )
        safe_rev = None
        review_doc = None
        prior_rev_existed = False
        prior_rev_bytes = None
        if record["kind"] == "film":
            safe_rev = control.safe_inputs_child(out_dir, "review.json")
            if safe_rev is None:
                raise OSError("Unsafe review.json path")
            from .storyboard import review_state
            review_doc = review_state(out_dir, strict=True)
            prior_rev_existed, prior_rev_bytes = control.safe_read_child_bytes(
                out_dir / "inputs", "review.json", max_bytes=control.SAFE_JSON_MAX_BYTES,
            )
        safe_st = None
        prior_st_existed = False
        if not record.get("demo"):
            safe_st = control.safe_output_child(out_dir, "state.json")
            if safe_st is None:
                raise OSError("Unsafe state.json path")
            prior_st_existed = control.safe_child_exists(out_dir, "state.json")
        prior_record = dict(record)
        candidate = dict(record)
        if not record.get("demo"):
            candidate["state_seeded"] = bool(prior_st_existed)
        candidate.pop("cleanup_failed", None)
        candidate.pop("cleanup_resolved", None)
        candidate.pop("stop_requested", None)
        candidate.pop("orphan_lock_unkeyed", None)
        for stale_key in (
            "progress_summary", "has_unsettled_tasks", "state_unreadable", "cost_cny", "billing_complete",
            "restart_prev_operation", "restart_prev_status", "restart_prev_error", "restart_staged_frame_revision",
        ):
            candidate.pop(stale_key, None)
        candidate.update(
            status="queued",
            error=None,
            operation=op_name,
            operation_id=uuid.uuid4().hex,
            restart_prev_operation=record.get("operation"),
            restart_prev_status=record.get("status"),
            restart_prev_error=record.get("error"),
        )
        prior_frame_bytes = None
        if staged_frame_edit is not None:
            _, prior_frame_bytes = control.safe_read_child_bytes(
                out_dir / "inputs", "frame-edit.json", max_bytes=control.SAFE_JSON_MAX_BYTES,
            )
            candidate["restart_staged_frame_revision"] = staged_frame_edit["revision"]
        # Persist queued record BEFORE mutating request.json so a crash between the two
        # writes lands in ACTIVE_STATUSES ('queued') and heals cleanly on startup.
        self.save(candidate)
        seed_state_attempted = False
        request_write_attempted = False
        staged_frame_attempted = False
        review_write_attempted = False
        try:
            control.fsync_directory(self.storage / "jobs")
            if record["kind"] == "film":
                review_write_attempted = True
                write_json(safe_rev, review_doc)
            if not record.get("demo") and not prior_st_existed:
                seed_state_attempted = True
                write_json(safe_st, {"frames": {}, "segs": {}} if record["kind"] == "film" else {})
                control.fsync_directory(out_dir)
                candidate["state_seeded"] = True
                self.save(candidate)
            if staged_frame_edit is not None:
                staged_frame_attempted = True
                write_json(out_dir / "inputs" / "frame-edit.json", staged_frame_edit)
            request_write_attempted = True
            write_json(safe_req, request)
            if unlink_inputs or staged_frame_edit is not None:
                control.fsync_directory(out_dir / "inputs")
            if staged_frame_edit is not None:
                candidate.pop("restart_staged_frame_revision", None)
                self.save(candidate)
            # Startup may restore the old operation until its new request is durable.
            for name in unlink_inputs:
                control.safe_unlink_child(out_dir / "inputs", name)
        except BaseException as exc:
            rollback_files = []
            request_rollback_failed = False
            request_matches_candidate = False
            if request_write_attempted:
                rollback_files.append((out_dir / "inputs", "request.json", prior_req_bytes if prior_req_existed else None))
            if review_write_attempted:
                rollback_files.append((out_dir / "inputs", "review.json", prior_rev_bytes if prior_rev_existed else None))
            if staged_frame_attempted:
                rollback_files.append((out_dir / "inputs", "frame-edit.json", prior_frame_bytes))
            if seed_state_attempted:
                rollback_files.append((out_dir, "state.json", None))
            for parent, name, raw in rollback_files:
                try:
                    if raw is None:
                        control.safe_unlink_child(parent, name)
                    else:
                        control.atomic_write_bytes_safe(parent / name, raw)
                except OSError as rb_exc:
                    self.append_job_log(
                        record["id"],
                        f"[WARN] Failed to roll back {name} after restart write error: {type(rb_exc).__name__}: {rb_exc}\n",
                        record=record,
                    )
                    if name == "request.json":
                        try:
                            exists, current_request = control.safe_read_child_bytes(
                                parent, name, max_bytes=control.SAFE_JSON_MAX_BYTES,
                            )
                        except OSError:
                            request_rollback_failed = True
                        else:
                            request_rollback_failed = (exists, current_request) != (prior_req_existed, prior_req_bytes)
                            request_matches_candidate = current_request == json.dumps(
                                request, ensure_ascii=False, indent=2,
                            ).encode("utf-8")
                        if request_rollback_failed:
                            break  # Retain companions while the new request may still be authoritative.
            preserve_candidate = request_rollback_failed
            settled_record = candidate if preserve_candidate else prior_record
            for field in ("log_alert_seq", "log_alert_counts", "log_alert_offset", "log_alert_in_traceback"):
                if field in record:
                    settled_record[field] = record[field]
            if preserve_candidate:
                candidate.update(status="failed", error=self.redact(f"{type(exc).__name__}: {exc}"))
                if request_matches_candidate:
                    for field in ("restart_prev_operation", "restart_prev_status", "restart_prev_error", "restart_staged_frame_revision"):
                        candidate.pop(field, None)
                else:
                    candidate.update(state_unreadable=True, billing_complete=False, error_code="rollback_failed")
                    candidate.pop("pid", None)
                    candidate.pop("pid_identity", None)
                record.clear()
                record.update(candidate)
                self._record_generation[record["id"]] = self._record_generation.get(record["id"], 0) + 1
                self.invalidate_summary_cache(record["id"])
            try:
                self.save(settled_record)
            except OSError as rb_exc:
                self.append_job_log(
                    record["id"],
                    f"[WARN] Failed to persist job record after restart write error: {type(rb_exc).__name__}: {rb_exc}\n",
                    record=record,
                )
            raise
        self._release_uncleaned_worker_lock(record["id"])
        popped_uncleaned = self._uncleaned_children.pop(record["id"], None)
        if popped_uncleaned is not None:
            win_job = getattr(popped_uncleaned, "windows_job", None)
            if win_job is not None and callable(getattr(win_job, "close_handle", None)):
                try:
                    win_job.close_handle()
                except OSError:
                    pass
        record.clear()
        record.update(candidate)
        self._record_generation[record["id"]] = self._record_generation.get(record["id"], 0) + 1
        self.invalidate_summary_cache(record["id"])
        self.launch(record, request, env)
        try:
            return self.snapshot(record["id"])
        except (JobLogUnsafeError, OSError):
            return self.snapshot(record["id"], include_logs=False)

    def start_video_operation(self, identifier, operation, env, version=None, number=None, *, prompt=None, prompt_format=None, prompt_version=None, scope=None, edited=None):
        from . import segments

        def _prepare_video_op(check_env, *, allow_probing=False, held_lock_dir=None):
            self.available(_allow_probing=allow_probing, _held_lock_dir=held_lock_dir)
            record = self.find(identifier)
            if record["kind"] != "film" or record["status"] not in SETTLED_STATUSES:
                raise InputError("segment_operation")
            snapshot = self.snapshot(identifier, include_logs=False, _held_lock_dir=held_lock_dir)
            if snapshot.get("state_unreadable") or not isinstance(snapshot.get("review"), dict):
                raise InputError("segment_operation")
            out = Path(record["output_dir"])
            request, req_bad = _load_validated_request(out, record)
            if req_bad or request is None:
                raise InputError("segment_operation")
            total_segs = len(snapshot["review"]["plan"]["segments"])
            affected_dirty = _dirty_affected_segments(request, out, total_segs) if snapshot["pending_video"] else set()
            if not snapshot["review"]["complete"]:
                raise InputError("review_required")
            if snapshot["pending_video"] and (operation not in ("segment", "rewrite_segment") or number in affected_dirty):
                raise InputError("review_required")
            if operation in ("assemble", "rewrite_prompts"):
                publishing_card = next((c for c in snapshot["segments"] if c["publishing"]), None)
                if publishing_card:
                    raise InputError("segment_publishing", number=publishing_card["number"])
                locked_card = next((c for c in snapshot["segments"] if c["task_pending"] or c["submission_unknown"]), None)
                if locked_card:
                    raise InputError("segment_locked", number=locked_card["number"])
            request.update(operation=operation)
            for key in ("redo", "reset_applied", "reset_skipped_segments", "segment_revision", "rewrite_scope", "drain_only", "drain_no_assemble", "_restore_operation", "_reconciled_segs", "_segment_preparation"):
                request.pop(key, None)
            if operation == "segment":
                request["segment"] = number
                request["_segment_preparation"] = segments.regeneration_plan(request, number, version, prompt=prompt, prompt_format=prompt_format, prompt_version=prompt_version)
                _validate_json_payload_size(request["_segment_preparation"], field="prompt", max_bytes=_edit_json_max_bytes())
            elif operation == "rewrite_segment":
                request["segment"] = number
                if isinstance(prompt, str):
                    segments._validate_single_segment_prompt_size(prompt, field="prompt")
            elif operation == "rewrite_prompts":
                request.pop("segment", None)
                request["rewrite_scope"] = scope
            probe_req = dict(request)
            try:
                preflight(request, check_env)
            finally:
                request.pop("_segment_preparation", None)
            size_check_req = (
                {**request, "segment_revision": "0" * 32}
                if operation in ("segment", "rewrite_segment", "rewrite_prompts")
                else request
            )
            _validate_request_json_size(size_check_req)
            return record, request, probe_req

        def _commit_video_op(record, request, launch_env, *, lock_handle=None):
            if lock_handle is not None:
                self._pending_worker_locks[identifier] = lock_handle
            created_revs: list[str] = []
            try:
                with self._rollback_companion_files(
                    Path(record["output_dir"]),
                    record,
                    ("segment-edit.json", "prompt-rewrite.json", "assembly-edit.json"),
                    include_state=True,
                    created_staged_revs=created_revs,
                ):
                    unlink_inputs = ()
                    if operation == "segment":
                        rev = segments.prepare_regeneration(request, number, version, prompt=prompt, prompt_format=prompt_format, prompt_version=prompt_version)
                        request["segment_revision"] = rev
                        if isinstance(rev, str) and rev:
                            created_revs.append(rev)
                    elif operation == "rewrite_segment":
                        request["segment_revision"], unlink_segment = segments.prepare_rewrite_segment(
                            request, number, prompt=prompt, prompt_format=prompt_format, prompt_version=prompt_version,
                            edited=edited, defer_unlink=True,
                        )
                        if unlink_segment:
                            unlink_inputs = ("segment-edit.json",)
                    elif operation == "rewrite_prompts":
                        request["segment_revision"], unlink_segment = segments.prepare_rewrite_prompts(request, scope=scope, defer_unlink=True)
                        if unlink_segment:
                            unlink_inputs = ("segment-edit.json",)
                    else:
                        if segments.prepare_assembly(request, version, defer_unlink=True):
                            unlink_inputs = ("segment-edit.json",)
                    return self.restart(record, request, launch_env, unlink_inputs=unlink_inputs)
            finally:
                leftover = self._pending_worker_locks.pop(identifier, None)
                if leftover is not None:
                    try:
                        leftover.close()
                    except OSError:
                        pass

        def _try_acquire_video_lock(*, allow_probing=False):
            self._check_not_busy(_allow_probing=allow_probing)
            rec0 = self.find(identifier)
            if rec0["kind"] != "film" or rec0["status"] not in SETTLED_STATUSES:
                raise InputError("segment_operation")
            return self._acquire_job_posix_lock(rec0, error_code="segment_operation")

        probing = False
        try:
            with self.lock:
                if self.env_provider is not None:
                    env = dict(self.env_provider())
                lock_handle, held_dir = _try_acquire_video_lock()
                try:
                    record, request, probe_request = _prepare_video_op(env, held_lock_dir=held_dir)
                    if self.before_video_launch is not None and not request["demo"] and operation == "segment":
                        if lock_handle is not None:
                            lock_handle.close()
                            lock_handle = None
                        self._probing_launch = True
                        probing = True
                    else:
                        handed = lock_handle
                        lock_handle = None
                        return _commit_video_op(record, request, env, lock_handle=handed)
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
            env = self._probe_before_video_launch(probe_request, env)
            with self.lock:
                env = self._refresh_env_under_lock(probe_request, env)
                lock_handle, held_dir = _try_acquire_video_lock(allow_probing=True)
                try:
                    record, request, _ = _prepare_video_op(env, allow_probing=True, held_lock_dir=held_dir)
                    handed = lock_handle
                    lock_handle = None
                    return _commit_video_op(record, request, env, lock_handle=handed)
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
        finally:
            if probing:
                with self.lock:
                    self._probing_launch = False

    def _safe_control_snapshot(self, identifier, fallback_record):
        try:
            return self.snapshot(identifier)
        except (JobLogUnsafeError, InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
            try:
                return self.snapshot(identifier, include_logs=False)
            except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                fallback = {k: v for k, v in fallback_record.items() if k not in ("pid", "lang", "state_seeded")}
                fallback["logs"] = None
                fallback["state_unreadable"] = True
                fallback["billing_complete"] = False
                return fallback

    def pause(self, identifier, *, operation_id=None):
        with self.lock:
            record = self.find(identifier)
            if operation_id is not None and record.get("operation_id") != operation_id:
                raise OperationMismatchError(operation_id, record.get("operation_id"), record["status"])
            if record["status"] != "pausing":
                if record["status"] not in ("queued", "running"):
                    raise JobControlStateError("job_not_active", status=record["status"])
                prev_status = record["status"]
                op_id = record.get("operation_id") or ""
                record["status"] = "pausing"
                try:
                    self.save(record)
                    control.write_control_file(
                        record["output_dir"],
                        {"action": "pause", "requested_at": time.time(), "operation_id": op_id},
                    )
                except OSError as exc:
                    record["status"] = prev_status
                    try:
                        self.save(record)
                    except OSError:
                        pass
                    raise ControlWriteError(str(exc)) from exc
                self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                self.invalidate_summary_cache(identifier)
            fallback_rec = dict(record)
        return self._safe_control_snapshot(identifier, fallback_rec)

    def stop(self, identifier, *, operation_id=None, wait_seconds=1.5):
        with self.lock:
            record = self.find(identifier)
            if operation_id is not None and record.get("operation_id") != operation_id:
                raise OperationMismatchError(operation_id, record.get("operation_id"), record["status"])
            early_status = 200 if record["status"] == "stopped" and operation_id is not None else None
            interrupted = record["status"] == "interrupted"
            pending_stop = interrupted and record.get("stop_requested")
            if pending_stop and not self._record_owns_live_process(record, mutate_stale=True)[0]:
                record.pop("stop_requested", None)
                record.pop("orphan_lock_unkeyed", None)
                record.update(status="stopped", error=None)
                if record.get("output_dir"):
                    self._restore_drain_operation_if_needed(
                        Path(record["output_dir"]), record, persist_record=self.save
                    )
                self._persist_settled_summary_fields(record, require_state_file=True)
                try:
                    self.save(record)
                except OSError:
                    pass
                self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                self.invalidate_summary_cache(identifier)
                early_status = 200
            if early_status is None:
                recovered_pid = _recoverable_worker_group(record) if interrupted and record.get("pid") is None else None
                orphan_record = record
                if recovered_pid is not None:
                    orphan_record = {**record, "pid": recovered_pid}
                    orphan_record.pop("pid_identity", None)
                orphan = interrupted and orphan_record.get("pid") is not None and _has_terminable_workbench_orphan(orphan_record)
                prior_process = {key: record[key] for key in ("pid", "pid_identity") if key in record}
                if pending_stop and not orphan:
                    early_status = 202
            if early_status is None:
                if not orphan and record["status"] not in ACTIVE_STATUSES:
                    raise JobControlStateError("job_not_active", status=record["status"])
                run_state = self._run_states.get(identifier)
                previous_op = record.get("operation_id")
                prev_unkeyed = bool(record.get("orphan_lock_unkeyed"))
                expected_lock_op = _expected_orphan_lock_op(record) if orphan else None
                expected_op = previous_op or (uuid.uuid4().hex if orphan else "")
                prev_status = record["status"]
                if prev_status != "stopping":
                    record["status"] = "stopping"
                    if orphan and not previous_op:
                        record["operation_id"] = expected_op
                        record["orphan_lock_unkeyed"] = True
                    try:
                        if orphan and recovered_pid is not None:
                            candidate = {**record, "pid": recovered_pid}
                            candidate.pop("pid_identity", None)
                            self.save(candidate)
                        else:
                            self.save(record)
                    except OSError as exc:
                        record["status"] = prev_status
                        if orphan:
                            _restore_orphan_stop_operation(record, previous_op, prev_unkeyed)
                        raise ControlWriteError(str(exc)) from exc
                    if orphan and recovered_pid is not None:
                        record["pid"] = recovered_pid
                        record.pop("pid_identity", None)
                    self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                    self.invalidate_summary_cache(identifier)
                child = self.children.get(identifier)
                if orphan:
                    run_state = self._run_states[identifier] = RunState(expected_op)
                should_spawn = orphan or bool(child is not None and run_state is not None and not run_state.stop_started)
                if should_spawn:
                    run_state.stop_started = True
                elif prev_status != "stopping":
                    self._write_stop_control(identifier, record, expected_op)
            else:
                fallback_rec = dict(record)

        if early_status is not None:
            snap = self._safe_control_snapshot(identifier, fallback_rec)
            if early_status == 202 and snap["status"] != "stopped":
                snap["poll_url"] = f"/api/jobs/{identifier}"
                return 202, snap
            return 200, snap

        if should_spawn:
            def _bg_stop():
                # Wait until the request has published the stop control file.
                with self.lock:
                    stop_out_dir = record.get("output_dir")
                    stop_kind = record.get("kind", "film")
                try:
                    # Bounded backend grace when a remote submit is mid-flight (submission_unknown on disk)
                    # so an in-flight provider response can persist its task_id before SIGTERM,
                    # completely decoupled from the HTTP client's wait_seconds timeout.
                    self._wait_submission_unknown_grace(
                        identifier,
                        stop_out_dir,
                        stop_kind,
                        lambda: child.poll() is None,
                        record=record,
                    )
                    stop_child(child)
                except Exception as exc:
                    with self.lock:
                        cur = self.records.get(identifier)
                        if cur is not None and cur.get("operation_id") == expected_op and cur.get("status") == "stopping":
                            err_text = self.redact(
                                message(
                                    "job_stop_cleanup_failed",
                                    cur.get("lang", "en"),
                                    pid=cur.get("pid") or identifier,
                                    detail=f"{type(exc).__name__}: {exc}",
                                )
                            )
                            run_state.cleanup_failed = True
                            run_state.cleanup_error = err_text
                            for stale_key in ("progress_summary", "has_unsettled_tasks", "state_unreadable", "cost_cny", "billing_complete"):
                                cur.pop(stale_key, None)
                            cur.pop("orphan_lock_unkeyed", None)
                            cur.update(status="failed", error=err_text, cleanup_failed=True)
                            self._persist_settled_summary_fields(cur, require_state_file=True)
                            try:
                                self.save(cur)
                            except OSError:
                                pass
                            self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                            self.invalidate_summary_cache(identifier)
                            has_sub_unknown = False
                            if stop_out_dir and not cur.get("demo"):
                                try:
                                    out_p = Path(stop_out_dir)
                                    if out_p.is_dir():
                                        blk_now, _ = unsettled_tasks(out_p, stop_kind)
                                        has_sub_unknown = any(b.get("state") == "submission_unknown" for b in blk_now)
                                except Exception:
                                    pass
                            run_state.outcome = RunOutcome(
                                identifier,
                                "failed",
                                expected_op,
                                error=err_text,
                                cleanup_failed=True,
                                has_unsettled_tasks=bool(cur.get("has_unsettled_tasks")),
                                state_unreadable=bool(cur.get("state_unreadable")),
                                has_submission_unknown=has_sub_unknown,
                            )
                            run_state.event.set()
            with self.lock:
                try:
                    if orphan:
                        self._spawn_orphan_stop_recovery(
                            identifier, expected_op, record.get("pid"), record.get("pid_identity"), record.get("output_dir"), run_state,
                            expected_lock_operation_id=expected_lock_op,
                        )
                    else:
                        threading.Thread(target=_bg_stop, daemon=True).start()
                except BaseException:
                    run_state.stop_started = False
                    if orphan and self._run_states.get(identifier) is run_state:
                        self._run_states.pop(identifier)
                    cur = self.records.get(identifier)
                    if (
                        prev_status != "stopping"
                        and cur is record
                        and (cur.get("operation_id") or "") == expected_op
                        and cur["status"] == "stopping"
                    ):
                        cur["status"] = prev_status
                        if orphan:
                            _restore_orphan_stop_operation(cur, previous_op, prev_unkeyed)
                            cur.pop("pid", None)
                            cur.pop("pid_identity", None)
                            cur.update(prior_process)
                        try:
                            self.save(cur)
                        except OSError:
                            pass
                        self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                        self.invalidate_summary_cache(identifier)
                    raise
                if (prev_status != "stopping" and self.records.get(identifier) is record
                        and (record.get("operation_id") or "") == expected_op and record["status"] == "stopping"):
                    self._write_stop_control(identifier, record, expected_op)

        if run_state is not None and wait_seconds > 0:
            run_state.event.wait(timeout=float(wait_seconds))

        if run_state is not None and run_state.outcome is not None:
            outcome = run_state.outcome
            same_op = False
            with self.lock:
                cur = self.records.get(identifier)
                same_op = bool(cur is not None and cur.get("operation_id") == outcome.operation_id)
            if same_op:
                try:
                    payload = self.snapshot(identifier)
                except JobLogUnsafeError:
                    try:
                        payload = self.snapshot(identifier, include_logs=False)
                    except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                        payload = outcome.to_payload()
                except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                    payload = outcome.to_payload()
                if payload.get("operation_id") != outcome.operation_id:
                    payload = outcome.to_payload()
            else:
                payload = outcome.to_payload()
            return (500 if outcome.cleanup_failed else 200), payload

        with self.lock:
            cur = self.records.get(identifier)
            same_op = bool(cur is not None and cur.get("operation_id") == expected_op)

        def superseded_outcome():
            outcome = run_state.outcome if run_state is not None else None
            if outcome is not None:
                return (500 if outcome.cleanup_failed else 200), outcome.to_payload()
            return 200, RunOutcome(identifier, "stopped", expected_op).to_payload()

        if not same_op:
            return superseded_outcome()
        try:
            payload = self.snapshot(identifier)
        except JobLogUnsafeError:
            try:
                payload = self.snapshot(identifier, include_logs=False)
            except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
                payload = None
        except (InputError, OSError, ValueError, TypeError, KeyError, AttributeError):
            payload = None
        if payload is None:
            with self.lock:
                cur = self.records.get(identifier)
                if cur is None or cur.get("operation_id") != expected_op:
                    return superseded_outcome()
                cur_status = cur.get("status") or "stopping"
                cur_error = cur.get("error")
                cur_cleanup_failed = bool(cur.get("cleanup_failed"))
            fallback = RunOutcome(
                identifier, cur_status, expected_op, error=cur_error, cleanup_failed=cur_cleanup_failed
            ).to_payload()
            if cur_status == "stopping":
                fallback["poll_url"] = f"/api/jobs/{identifier}"
                return 202, fallback
            if cur_cleanup_failed:
                return 500, fallback
            return 200, fallback
        if payload.get("operation_id") != expected_op:
            return superseded_outcome()
        if payload.get("status") == "stopping":
            payload["poll_url"] = f"/api/jobs/{identifier}"
            return 202, payload
        if payload.get("cleanup_failed"):
            return 500, payload
        return 200, payload

    def _write_stop_control(self, identifier, record, operation_id):
        try:
            control.write_control_file(
                record["output_dir"],
                {"action": "stop", "requested_at": time.time(), "operation_id": operation_id},
            )
        except OSError as exc:
            self.append_job_log(
                identifier,
                f"[WARN] Failed to write stop control file ({type(exc).__name__}: {exc}); continuing local termination.\n",
                record=record,
            )

    def delete(self, identifier, *, force=False, acknowledge_unsettled=False):
        if not isinstance(identifier, str) or not JOB_ID_RE.fullmatch(identifier):
            raise InputError("invalid", field="id", value=str(identifier)[:64], reason="choice")
        with self.lock:
            jobs_dir = self.storage / "jobs"
            if control._has_symlink_ancestor(jobs_dir):
                raise JobLogUnsafeError()
            record = self.find(identifier)
            json_path = jobs_dir / f"{identifier}.json"
            log_path = jobs_dir / f"{identifier}.log"
            if control.is_reparse_or_symlink(json_path) or control.is_reparse_or_symlink(log_path):
                raise JobLogUnsafeError()
            if (
                self._probing_launch
                or record["status"] in ACTIVE_STATUSES
                or identifier in self.children
                or self._record_owns_live_process(record, mutate_stale=True)[0]
            ):
                raise JobControlStateError("job_delete_active")
            out_dir = Path(record["output_dir"])
            delete_lock_handle = None
            try:
                dir_state = _probe_output_dir_state(out_dir)
                if worker_locked is _DEFAULT_WORKER_LOCKED:
                    archived_succeeded = (
                        record.get("status") == "succeeded"
                        and not record.get("has_unsettled_tasks")
                    )
                    allow_archived_force = bool(
                        force
                        and acknowledge_unsettled is True
                        and archived_succeeded
                    )
                    if dir_state == "unreadable":
                        if control._has_symlink_ancestor(out_dir) or control.is_reparse_or_symlink(out_dir):
                            raise JobControlStateError("job_delete_active")
                        is_perm_err = False
                        try:
                            os.stat(out_dir)
                        except OSError as exc:
                            is_perm_err = exc.errno in (errno.EACCES, errno.EROFS)
                        if not is_perm_err or not archived_succeeded:
                            raise JobControlStateError("job_delete_active")
                        if record.get("demo") and not allow_archived_force:
                            raise JobControlStateError("job_delete_active")
                    elif dir_state == "dir":
                        inputs_dir = out_dir / "inputs"
                        inputs_state = _probe_output_dir_state(inputs_dir)
                        if inputs_state == "unreadable":
                            if control._has_symlink_ancestor(inputs_dir) or control.is_reparse_or_symlink(inputs_dir):
                                raise JobControlStateError("job_delete_active")
                            is_inputs_perm = False
                            try:
                                os.stat(inputs_dir)
                            except OSError as exc:
                                is_inputs_perm = exc.errno in (errno.EACCES, errno.EROFS)
                            if not (is_inputs_perm and allow_archived_force):
                                raise JobControlStateError("job_delete_active")
                        elif inputs_state == "dir":
                            lock_path = inputs_dir / "worker.lock"
                            lock_confirmed_absent = False
                            lock_is_regular = False
                            try:
                                lst = os.lstat(lock_path)
                            except (FileNotFoundError, NotADirectoryError):
                                lock_confirmed_absent = True
                            except OSError as exc:
                                if (not allow_archived_force or exc.errno not in (errno.EACCES, errno.EROFS)
                                        or control._has_symlink_ancestor(inputs_dir) or control.is_reparse_or_symlink(inputs_dir)):
                                    raise JobControlStateError("job_delete_active") from exc
                            else:
                                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                                    raise JobControlStateError("job_delete_active")
                                lock_is_regular = True
                            if lock_confirmed_absent or lock_is_regular:
                                try:
                                    if os.name == "nt":
                                        delete_lock_handle = control.acquire_windows_worker_lock(out_dir, create=lock_confirmed_absent)
                                    else:
                                        import fcntl

                                        fd = control.open_safe_posix_worker_lock(out_dir, create=lock_confirmed_absent)
                                        delete_lock_handle = os.fdopen(fd, "rb")
                                        try:
                                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                            control.verify_posix_worker_lock(out_dir, fd)
                                        except OSError as exc:
                                            delete_lock_handle.close()
                                            delete_lock_handle = None
                                            raise JobControlStateError("job_delete_active") from exc
                                        except BaseException:
                                            delete_lock_handle.close()
                                            delete_lock_handle = None
                                            raise
                                except BlockingIOError as exc:
                                    raise JobControlStateError("job_delete_active") from exc
                                except OSError as exc:
                                    is_readonly_or_perm = exc.errno in (errno.EACCES, errno.EROFS)
                                    still_absent = False
                                    if lock_confirmed_absent and is_readonly_or_perm:
                                        try:
                                            if not control._supports_posix_dir_fd_ops():
                                                lock_path.lstat()
                                            else:
                                                dfd = control._open_safe_inputs_dir_fd(out_dir)
                                                try:
                                                    os.lstat("worker.lock", dir_fd=dfd)
                                                finally:
                                                    os.close(dfd)
                                        except FileNotFoundError:
                                            still_absent = True
                                        except OSError:
                                            still_absent = False
                                    if not (
                                        (still_absent and is_readonly_or_perm)
                                        or (lock_is_regular and is_readonly_or_perm and allow_archived_force)
                                    ):
                                        raise JobControlStateError("job_delete_active") from exc
            except PermissionError as exc:
                if delete_lock_handle is not None:
                    delete_lock_handle.close()
                raise JobControlStateError("job_delete_active") from exc
            try:
                if dir_state == "dir":
                    blocking, unreadable = unsettled_tasks(out_dir, record["kind"], demo=record.get("demo"))
                    legacy_untracked = "has_unsettled_tasks" not in record or "state_unreadable" not in record
                    if (
                        not unreadable
                        and not record.get("demo")
                        and (blocking or record.get("has_unsettled_tasks") or record.get("state_unreadable") or legacy_untracked)
                    ):
                        missing_file = _missing_expected_state_file(
                            out_dir,
                            record,
                            require_operation_files=bool(
                                record.get("state_unreadable")
                                or record.get("has_unsettled_tasks")
                                or (legacy_untracked and record.get("status") not in ("succeeded", "failed"))
                            ),
                            require_staged_for_active_edit=bool(blocking),
                        )
                        if missing_file is not None:
                            unreadable = True
                            blocking.append({
                                "kind": record["kind"],
                                "key_or_number": identifier,
                                "provider": "unknown",
                                "state": "state_missing",
                                "task_id": None,
                                "file": missing_file,
                            })
                elif dir_state == "unreadable":
                    blocking = []
                    if record.get("demo"):
                        unreadable = False
                    else:
                        unreadable = True
                        blocking.append({
                            "kind": record["kind"],
                            "key_or_number": identifier,
                            "provider": "unknown",
                            "state": "state_unreadable",
                            "task_id": None,
                            "file": str(out_dir),
                        })
                else:
                    blocking = []
                    if record.get("demo"):
                        unreadable = False
                    elif "has_unsettled_tasks" not in record or "state_unreadable" not in record:
                        unreadable = True
                    else:
                        unreadable = bool(record.get("has_unsettled_tasks") or record.get("state_unreadable"))
                    unreadable |= _safe_finite_float(record.get("cost_cny"))[1]
                    if record.get("has_unsettled_tasks") or unreadable:
                        blocking.append({
                            "kind": record["kind"],
                            "key_or_number": identifier,
                            "provider": "unknown",
                            "state": "output_dir_missing",
                            "task_id": None,
                            "file": str(out_dir),
                        })
                unreadable |= record.get("error_code") == "rollback_failed"
                if (blocking or unreadable) and not (force and acknowledge_unsettled is True):
                    raise DeleteBlockedError(
                        job_id=identifier,
                        status=record["status"],
                        blocking_items=blocking,
                        state_unreadable=unreadable,
                    )
                try:
                    _unlink_with_retry(log_path)
                except OSError as exc:
                    raise DeleteIOError(log_path, str(exc), side_effects="none") from exc
                try:
                    _unlink_with_retry(json_path)
                except OSError as exc:
                    raise DeleteIOError(json_path, str(exc), side_effects="partial") from exc
                self.records.pop(identifier, None)
                self._log_trackers.pop(identifier, None)
                self._purge_log_cursor_anchors(identifier)
                self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
                self.invalidate_summary_cache(identifier)
            finally:
                if delete_lock_handle is not None:
                    try:
                        delete_lock_handle.close()
                    except OSError:
                        pass
        return {"deleted": True, "id": identifier}

    def resume(self, identifier, env, *, intent=None, operation_id=None):
        if intent is not None and intent not in ("retrieve_only",):
            raise InputError("invalid", field="intent", value=str(intent)[:64], reason="choice")

        def _prepare_resume(check_env, *, allow_probing=False, held_lock_dir=None):
            record = self.find(identifier)
            if operation_id is not None and record.get("operation_id") != operation_id:
                raise OperationMismatchError(operation_id, record.get("operation_id"), record["status"])
            snapshot = self.snapshot(identifier, include_logs=False, _held_lock_dir=held_lock_dir)
            remaining_frames = bool(snapshot.get('can_resume_frames'))
            remaining_pipeline = bool(snapshot.get('can_resume_pipeline'))
            retrieve_safe = intent == "retrieve_only" and snapshot.get("recovery_action") == "retrieve_only"
            state_readable = not snapshot.get("state_unreadable") or retrieve_safe
            has_settled_retrieve = (
                intent == "retrieve_only"
                and state_readable
                and record["status"] in SETTLED_STATUSES
                and (
                    any(f.get("task_pending") for f in (snapshot.get("storyboard") or []))
                    or any(c.get("task_pending") for c in (snapshot.get("segments") or []))
                    or bool(snapshot.get("has_unsettled_tasks"))
                )
            )
            if record["status"] not in RESUMABLE_STATUSES and not remaining_frames and not remaining_pipeline and not has_settled_retrieve:
                raise InputError("resume")
            self.available(_allow_probing=allow_probing, _held_lock_dir=held_lock_dir)
            out_dir = Path(record["output_dir"])
            if not out_dir.is_dir():
                raise InputError("job_output_dir_missing", path=str(out_dir))
            req_path = control.safe_inputs_child(out_dir, "request.json")
            if req_path is None:
                raise InputError("job_prefill_corrupt", detail="unsafe request.json path")
            request, req_bad = _safe_read_json_dict(req_path)
            if req_bad:
                raise InputError("job_prefill_corrupt", detail="invalid JSON")
            if request is None:
                raise InputError("job_prefill_missing")
            request, pin_bad = _validate_and_pin_request(
                request,
                record,
                allow_frame_failure_downgrade=_allow_frame_failure_downgrade(out_dir, request, record),
            )
            if pin_bad or request is None:
                raise InputError("job_prefill_corrupt", detail="request.json does not match job record")
            if not state_readable:
                raise InputError("resume")
            if request.get("kind") == "film" and not isinstance(snapshot.get("review"), dict):
                raise InputError("resume")
            fe_resume_path = control.safe_inputs_child(out_dir, "frame-edit.json")
            restore_op = request.get("_restore_operation")
            restore_edit_name = _drain_restore_edit_name(restore_op)
            if restore_edit_name is not None:
                restore_edit, restore_bad = _read_drain_restore_edit(out_dir, restore_edit_name)
                if restore_bad:
                    raise InputError("resume")
                if restore_edit and not restore_edit.get("applied"):
                    request["operation"] = restore_op
            if intent != "retrieve_only":
                request.pop("_restore_operation", None)
            original_operation = request.get("operation", "pipeline")
            has_locked_seg_edit = has_locked_frame_edit = False
            pending_frame = None
            if request["kind"] == "film":
                from . import segments
                pending_frame, frame_bad = _safe_read_json_dict(fe_resume_path) if fe_resume_path is not None else (None, True)
                if frame_bad:
                    raise InputError("resume")
                has_locked_frame_edit = not _frame_edit_safe_to_route_away(pending_frame, False, out_dir=out_dir)
                seg_context = segments.read_context(request)
                has_locked_seg_edit = segments.pending_edit_locked(request, seg_context)
                if seg_context.get("state_unreadable"):
                    raise InputError("resume")
            if has_locked_seg_edit:
                remaining_pipeline = False
                if intent is None and remaining_frames:
                    raise InputError("resume")
            frame_edit_retrievable = False
            seg_edit_retrievable = False
            has_retrievable_frame = False
            has_retrievable_seg = False
            preserve_frame_edit_draft = False
            restore_segment_operation = None
            if intent == "retrieve_only":
                if request["kind"] == "film":
                    from .storyboard import frame_records
                    saved_frames = frame_records(request)
                    has_retrievable_frame = any(
                        frames.task_pending(saved_frames.get(card["key"], {}))
                        for card in (snapshot.get("storyboard") or [])
                    )
                has_retrievable_seg = not has_locked_seg_edit and any(
                    c.get("task_pending") for c in (snapshot.get("segments") or [])
                )
                one_retrievable = False
                if request.get("kind") == "one":
                    one_state_path = control.safe_output_child(out_dir, "state.json")
                    one_st, _ = _safe_read_state_json_dict(one_state_path) if one_state_path is not None else (None, True)
                    one_retrievable = bool(
                        one_st and one_st.get("task") and not one_st.get("terminal_failed")
                        and not (_has_safe_one_clip(out_dir) and film.video_download_recorded(one_st))
                    )
                if request.get("operation") == "frame":
                    frame_edit_retrievable = _retrievable_frame_edit(pending_frame)
                if request.get("operation") == "segment":
                    seg_edit_retrievable = segments.edit_retrievable(request, seg_context)
                if not (has_retrievable_frame or has_retrievable_seg or one_retrievable or frame_edit_retrievable or seg_edit_retrievable):
                    raise InputError("resume" if has_locked_seg_edit or has_locked_frame_edit else "resume_retrieve_none")
                request["drain_only"] = True
                drain_routed_to_pipeline = False

                def _should_preserve_frame_edit(fe_cur):
                    return bool(
                        fe_cur
                        and not fe_cur.get("applied")
                        and not fe_cur.get("downloaded")
                        and not fe_cur.get("submission_unknown")
                        and not fe_cur.get("task")
                        and (
                            fe_cur.get("submission_unlocked")
                            or not (fe_cur.get("error") or fe_cur.get("moderation_error") or fe_cur.get("task_failed"))
                        )
                    )

                if (
                    request.get("operation") in _SEGMENT_EDIT_OPERATIONS
                    and not remaining_pipeline
                    and has_retrievable_seg
                ):
                    remaining_pipeline = True
                    drain_routed_to_pipeline = True
                if (
                    request.get("operation") in ("frame", "frames")
                    and not remaining_pipeline
                    and not frame_edit_retrievable
                    and has_retrievable_seg
                ):
                    if request.get("operation") == "frames":
                        remaining_pipeline = True
                        drain_routed_to_pipeline = True
                    else:
                        fe_cur, fe_bad = _safe_read_json_dict(out_dir / "inputs" / "frame-edit.json")
                        if _frame_edit_safe_to_route_away(fe_cur, fe_bad, out_dir=out_dir):
                            remaining_pipeline = True
                            drain_routed_to_pipeline = True
                            if _should_preserve_frame_edit(fe_cur):
                                preserve_frame_edit_draft = True
                                request["_restore_operation"] = "frame"
                if request.get("operation") == "frame" and not remaining_frames and not remaining_pipeline and not frame_edit_retrievable and has_retrievable_frame:
                    fe_cur, fe_bad = _safe_read_json_dict(out_dir / "inputs" / "frame-edit.json")
                    if _frame_edit_safe_to_route_away(fe_cur, fe_bad, out_dir=out_dir):
                        remaining_frames = True
                        if _should_preserve_frame_edit(fe_cur):
                            preserve_frame_edit_draft = True
                            request["_restore_operation"] = "frame"
                if (
                    request.get("operation") == "frame"
                    and not preserve_frame_edit_draft
                    and (
                        remaining_pipeline
                        or (remaining_frames and not (has_retrievable_seg or frame_edit_retrievable or seg_edit_retrievable))
                    )
                ):
                    fe_cur, fe_bad = _safe_read_json_dict(out_dir / "inputs" / "frame-edit.json")
                    if not fe_bad and _should_preserve_frame_edit(fe_cur):
                        preserve_frame_edit_draft = True
                        request["_restore_operation"] = "frame"
                if has_retrievable_frame and not seg_edit_retrievable and (
                    (has_locked_seg_edit and original_operation != "frame")
                    or (
                        request.get("operation") in _SEGMENT_EDIT_OPERATIONS
                        and not remaining_frames and not remaining_pipeline and not has_retrievable_seg
                    )
                ):
                    remaining_frames = True
                    if has_locked_seg_edit and original_operation != "frames":
                        restore_segment_operation = original_operation
                drain_no_assemble = bool(
                    (has_retrievable_seg or has_retrievable_frame)
                    and (
                        drain_routed_to_pipeline
                        or request.get("operation") == "pipeline"
                        or remaining_pipeline
                    )
                    and (
                        not (snapshot.get("review") or {}).get("complete")
                        or snapshot.get("pending_video")
                        or snapshot.get("state_unreadable")
                    )
                )
                if drain_no_assemble:
                    request["drain_no_assemble"] = True
                else:
                    request.pop("drain_no_assemble", None)
            else:
                drain_no_assemble = False
                request.pop("drain_only", None)
                request.pop("drain_no_assemble", None)
            if remaining_pipeline:
                request['operation'] = 'pipeline'
                for key in ('segment', 'segment_revision', 'rewrite_scope', 'redo', 'reset_applied', 'reset_skipped_segments'):
                    request.pop(key, None)
            elif remaining_frames and not (
                intent == "retrieve_only"
                and ((has_retrievable_seg and request.get("operation") == "pipeline")
                     or frame_edit_retrievable or seg_edit_retrievable)
            ):
                request["operation"] = "frames"
                if restore_segment_operation is None:
                    for key in ("segment", "segment_revision", "rewrite_scope", "redo", "reset_applied", "reset_skipped_segments"):
                        request.pop(key, None)
            if request["kind"] == "film" and (request.get("operation") in ("segment", "assemble", "rewrite_segment", "rewrite_prompts") or remaining_pipeline):
                total_segs = len(snapshot["review"]["plan"]["segments"])
                affected_dirty = _dirty_affected_segments(request, out_dir, total_segs) if snapshot["pending_video"] else set()
                allow_drain_bypass = bool(
                    intent == "retrieve_only"
                    and ((has_retrievable_seg and remaining_pipeline) or seg_edit_retrievable)
                )
                if not snapshot["review"]["complete"] and not allow_drain_bypass:
                    raise InputError("review_required")
                if snapshot["pending_video"] and not allow_drain_bypass and (
                    request.get("operation") not in ("segment", "rewrite_segment")
                    or remaining_pipeline
                    or request.get("segment") in affected_dirty
                ):
                    raise InputError("review_required")
            elif request["kind"] == "one" or request.get("operation") != "frame":
                one_inflight = False
                if request.get("kind") == "one":
                    one_st_path = control.safe_output_child(out_dir, "state.json")
                    if one_st_path is not None:
                        saved_one, one_bad = _safe_read_state_json_dict(one_st_path)
                        if not one_bad and isinstance(saved_one, dict):
                            one_inflight = bool(saved_one.get("task") and (saved_one.get("h3") or request.get("drain_only")))
                if not one_inflight:
                    request = validate(request, self.root, normalized_times=True)
            if intent == "retrieve_only":
                request["drain_only"] = True
                if drain_no_assemble:
                    request["drain_no_assemble"] = True
                else:
                    request.pop("drain_no_assemble", None)
                if preserve_frame_edit_draft:
                    request["_restore_operation"] = "frame"
                elif restore_segment_operation is not None:
                    request["_restore_operation"] = restore_segment_operation
                else:
                    request.pop("_restore_operation", None)
            else:
                request.pop("drain_only", None)
                request.pop("drain_no_assemble", None)
                request.pop("_restore_operation", None)
            if (
                intent != "retrieve_only"
                and request["kind"] == "film"
                and request.get("operation") == "pipeline"
                and snapshot.get("pending_video")
                and snapshot["review"]["complete"]
                and (not (request.get("redo") and not request.get("reset_applied"))
                     or request.get("reset_skipped_segments"))
            ):
                from .storyboard import review_state
                dirty = list(review_state(out_dir).get("dirty_segments") or [])
                if dirty:
                    request["redo"] = dirty
                    request["reset_applied"] = False
                    request.pop("reset_skipped_segments", None)
            if (
                request["kind"] == "film"
                and request["operation"] == "pipeline"
                and not snapshot["review"]["complete"]
                and not (intent == "retrieve_only" and has_retrievable_seg)
            ):
                # Old/interrupted jobs cannot bypass the newly required review via resume.
                request["operation"] = "frames"
                request.pop("redo", None)
                request.pop("reset_applied", None)
                request.pop("reset_skipped_segments", None)
            if request["kind"] == "one" and snapshot.get("can_resume_video") is False and not retrieve_safe:
                raise InputError("resume")
            resolved_op = request.get("operation", "pipeline")
            if has_locked_frame_edit and resolved_op != "frame" and not (
                intent == "retrieve_only" and resolved_op == "segment" and seg_edit_retrievable
            ):
                raise InputError("resume")
            if resolved_op == "frame" and pending_frame and not pending_frame.get("applied") and pending_frame.get("submission_unlocked"):
                raise InputError("resume")
            retrieve_op_ok = False
            if intent == "retrieve_only" and request["kind"] == "film":
                if resolved_op == "pipeline":
                    retrieve_op_ok = not has_locked_seg_edit and bool(has_retrievable_seg or has_retrievable_frame)
                elif resolved_op == "frames":
                    retrieve_op_ok = bool(has_retrievable_frame)
                elif resolved_op == "frame":
                    retrieve_op_ok = frame_edit_retrievable and not _frame_edit_blocker(
                        request, pending_frame, snapshot["storyboard"], seg_context, len(snapshot["segments"]),
                    )
                elif resolved_op == "segment":
                    retrieve_op_ok = seg_edit_retrievable
                if not retrieve_op_ok:
                    raise InputError("resume" if has_locked_frame_edit or snapshot.get("can_resume_video") is False else "resume_retrieve_none")
            can_drain_pipeline = (
                state_readable
                and (
                    (remaining_pipeline and not any(c["submission_unknown"] for c in snapshot["segments"]) and any(c["task_pending"] for c in snapshot["segments"]))
                    or (intent == "retrieve_only" and retrieve_op_ok)
                )
            )
            downgraded_to_frames = original_operation == "pipeline" and request.get("operation") == "frames"
            frames_blocked = any(f.get("submission_unknown") for f in snapshot["storyboard"])
            op_is_frames = request.get("operation") == "frames"
            if (
                request["kind"] == "film"
                and request.get("operation") in ("frames", "frame", "segment", "pipeline", "rewrite_segment", "rewrite_prompts", "assemble")
                and (
                    (has_locked_seg_edit or frames_blocked or any(c["submission_unknown"] for c in snapshot["segments"]))
                    if downgraded_to_frames
                    else ((frames_blocked and op_is_frames) or snapshot.get("can_resume_video") is False)
                )
                and not can_drain_pipeline
            ):
                raise InputError("resume")
            if request["kind"] == "film" and request["operation"] == "frames":
                request["resume_frame_tasks"] = True
            has_inflight_segments = any(c["task_pending"] for c in snapshot["segments"])
            unblock_pipeline = request["kind"] == "film" and request.get("operation") == "pipeline" and not has_inflight_segments and not request.get("drain_only")
            if (remaining_pipeline or unblock_pipeline or (request["kind"] == "film"
                    and request.get("operation") == "pipeline" and not request.get("drain_only"))):
                from . import segments
                reconciled_segs, _, _ = segments.preview_reconciled_segments(
                    out_dir, keep_pending=False, supersede=False, drain_siblings=has_inflight_segments, demo=request.get("demo"),
                )
                if remaining_pipeline:
                    try:
                        reconciled_segs, _, _ = segments.preview_reconciled_prompt_rewrite(
                            out_dir, request, base_records=reconciled_segs, archive_single_except=0, drain_siblings=has_inflight_segments,
                        )
                    except OSError as exc:
                        raise InputError("resume") from exc
                if unblock_pipeline:
                    reconciled_segs = {
                        k: ({rk: rv for rk, rv in rec.items() if rk not in ("attempt_blocked", "error")}
                            if rec.get("attempt_blocked") else rec)
                        for k, rec in reconciled_segs.items()
                    }
                request["_reconciled_segs"] = reconciled_segs
            probe_req = dict(request)
            try:
                preflight(request, check_env)
            except OSError as exc:
                raise InputError("resume") from exc
            finally:
                request.pop("_reconciled_segs", None)
            _validate_request_json_size(request)
            return record, out_dir, request, original_operation, remaining_frames, remaining_pipeline, has_inflight_segments, unblock_pipeline, preserve_frame_edit_draft, probe_req

        def _try_acquire_resume_lock():
            rec0 = self.find(identifier)
            if operation_id is not None and rec0.get("operation_id") != operation_id:
                raise OperationMismatchError(operation_id, rec0.get("operation_id"), rec0["status"])
            if rec0["status"] in ACTIVE_STATUSES:
                raise InputError("resume")
            return self._acquire_job_posix_lock(rec0, error_code="resume")

        def _commit_resume(record, out_dir, request, original_operation, remaining_frames, remaining_pipeline, has_inflight_segments, unblock_pipeline, preserve_frame_edit_draft, launch_env, *, lock_handle=None):
            if lock_handle is not None:
                self._pending_worker_locks[identifier] = lock_handle
            try:
                with self._rollback_companion_files(
                    out_dir,
                    record,
                    ("frame-edit.json", "segment-edit.json", "prompt-rewrite.json"),
                    include_state=True,
                ):
                    unlink_inputs = []
                    resuming_pipeline = (request["kind"] == "film" and request.get("operation") == "pipeline"
                                         and not request.get("drain_only"))
                    if remaining_pipeline or resuming_pipeline:
                        from . import segments
                        if segments.reconcile_pending_segment(out_dir, drain_siblings=has_inflight_segments, defer_unlink=True, demo=request.get("demo")):
                            unlink_inputs.append("segment-edit.json")
                    elif (intent == "retrieve_only" and request["kind"] == "film" and request.get("operation") == "pipeline"
                          and not request.get("_restore_operation")):
                        from . import segments
                        seg_context = segments.read_context(request)
                        if (not segments.pending_edit_locked(request, seg_context)
                                and not seg_context.get("state_unreadable")
                                and (seg_context.get("staged") or {}).get("terminal_failed")
                                and segments.reconcile_pending_segment(out_dir, drain_siblings=has_inflight_segments, defer_unlink=True, demo=request.get("demo"))):
                            unlink_inputs.append("segment-edit.json")
                    if remaining_pipeline:
                        segments.reconcile_pending_prompt_rewrite(out_dir, request, archive_single_except=0, clear_all=True, drain_siblings=has_inflight_segments)
                    if unblock_pipeline:
                        from h3ref import film
                        job = film.Job(out_dir)
                        cleared_blocker = False
                        for rec in job.state.get("segs", {}).values():
                            if rec.pop("attempt_blocked", None) is not None:
                                rec.pop("error", None)
                                cleared_blocker = True
                        if cleared_blocker:
                            job.save()
                    frame_edit_path = control.safe_inputs_child(out_dir, "frame-edit.json")
                    pending_frame, frame_edit_bad = (
                        _safe_read_json_dict(frame_edit_path) if frame_edit_path is not None else (None, True)
                    )
                    discard_frame_edit = (
                        not preserve_frame_edit_draft
                        and _drain_restore_edit_name(request.get("_restore_operation")) != "segment-edit.json"
                        and request.get("operation") != "frame"
                        and (remaining_frames or (remaining_pipeline and original_operation == "frame")
                             or (resuming_pipeline and (pending_frame or {}).get("applied")))
                        and pending_frame is not None
                    )
                    safe_to_discard = _frame_edit_safe_to_route_away(pending_frame, frame_edit_bad, out_dir=out_dir)
                    if (request.get("operation") == "frames" and pending_frame is not None
                            and not preserve_frame_edit_draft and request.get("_restore_operation") != "frame"
                            and _drain_restore_edit_name(request.get("_restore_operation")) != "segment-edit.json"):
                        discard_frame_edit |= (not request.get("drain_only") or bool(
                            pending_frame.get("task_failed") or pending_frame.get("moderation_error")
                        ))
                    if discard_frame_edit:
                        if not safe_to_discard:
                            raise InputError("resume")
                        from h3ref import film, frames
                        from .storyboard import save_frame_failure
                        if not request.get("demo") and pending_frame and not pending_frame.get("applied"):
                            _require_discardable_frame_edit(out_dir, pending_frame, "resume")
                            if pending_frame.get("task_failed") or pending_frame.get("moderation_error"):
                                mod_err = pending_frame.get("moderation_error")
                                err_text = pending_frame.get("error") or (
                                    str(frames.ContentPolicyError(mod_err)) if mod_err
                                    else message("frame_task_failed", _job_locale(record, request), task=pending_frame.get("task"), reason="")
                                )
                                save_frame_failure(request, {**pending_frame, "prompt": pending_frame.get("prompt", "")}, err_text, mod_err)
                            elif (pending_frame.get("error") or pending_frame.get("submission_unlocked")) and not pending_frame.get("task"):
                                prev_frame = pending_frame.get("previous") or {}
                                has_valid_png = (
                                    control.has_nonempty_regular_file(out_dir, f"frames/{pending_frame['key']}.png")
                                    and not prev_frame.get("error") and not prev_frame.get("moderation_error")
                                )
                                if not has_valid_png:
                                    _save_discarded_frame_error(
                                        out_dir, pending_frame,
                                        pending_frame.get("error") or message("frame_submission_unlocked", _job_locale(record, request)),
                                    )
                        unlink_inputs.append("frame-edit.json")
                    return self.restart(record, request, launch_env, unlink_inputs=tuple(unlink_inputs))
            finally:
                leftover = self._pending_worker_locks.pop(identifier, None)
                if leftover is not None:
                    try:
                        leftover.close()
                    except OSError:
                        pass

        probing = False
        try:
            with self.lock:
                if self.env_provider is not None:
                    env = dict(self.env_provider())
                lock_handle, held_dir = _try_acquire_resume_lock()
                try:
                    record, out_dir, request, original_operation, remaining_frames, remaining_pipeline, has_inflight_segments, unblock_pipeline, preserve_frame_edit_draft, probe_request = _prepare_resume(env, held_lock_dir=held_dir)
                    if self.before_video_launch is not None and not request["demo"]:
                        if lock_handle is not None:
                            lock_handle.close()
                            lock_handle = None
                        self._probing_launch = True
                        probing = True
                    else:
                        handed = lock_handle
                        lock_handle = None
                        return _commit_resume(record, out_dir, request, original_operation, remaining_frames, remaining_pipeline, has_inflight_segments, unblock_pipeline, preserve_frame_edit_draft, env, lock_handle=handed)
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
            env = self._probe_before_video_launch(probe_request, env)
            with self.lock:
                env = self._refresh_env_under_lock(probe_request, env)
                lock_handle, held_dir = _try_acquire_resume_lock()
                try:
                    record, out_dir, request, original_operation, remaining_frames, remaining_pipeline, has_inflight_segments, unblock_pipeline, preserve_frame_edit_draft, _ = _prepare_resume(env, allow_probing=True, held_lock_dir=held_dir)
                    handed = lock_handle
                    lock_handle = None
                    return _commit_resume(record, out_dir, request, original_operation, remaining_frames, remaining_pipeline, has_inflight_segments, unblock_pipeline, preserve_frame_edit_draft, env, lock_handle=handed)
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
        finally:
            if probing:
                with self.lock:
                    self._probing_launch = False

    @staticmethod
    def _restore_drain_operation_if_needed(
        out_dir, record: dict, request: dict | None = None, *, persist_record=None
    ) -> None:
        raw_req = os.path.join(os.fspath(out_dir), "inputs", "request.json")
        if not os.path.isfile(raw_req):
            return
        req_path = control.safe_inputs_child(out_dir, "request.json")
        if req_path is None:
            return
        req = request
        if req is None:
            raw, bad = _load_validated_request(Path(out_dir), record)
            if bad or raw is None:
                return
            req = raw
        else:
            pinned, bad = _validate_and_pin_request(req, record)
            if bad or pinned is None:
                return
            req = pinned
        restore_op = req.get("_restore_operation")
        restore_edit_name = _drain_restore_edit_name(restore_op)
        if restore_edit_name is None:
            return
        restore_edit, restore_bad = _read_drain_restore_edit(out_dir, restore_edit_name)
        if restore_bad:
            return
        restored_req = dict(req)
        if restore_edit and not restore_edit.get("applied"):
            if persist_record is not None:
                candidate = dict(record)
                candidate["operation"] = restore_op
                try:
                    persist_record(candidate)
                except (OSError, NotImplementedError):
                    return
            record["operation"] = restore_op
            restored_req["operation"] = restore_op
        restored_req.pop("_restore_operation", None)
        restored_req.pop("drain_only", None)
        restored_req.pop("drain_no_assemble", None)
        try:
            write_json(req_path, restored_req)
        except (OSError, NotImplementedError):
            pass

    @staticmethod
    def _heal_frame_failure_downgrade_if_needed(out_dir, record: dict) -> None:
        if record.get("kind") != "film" or record.get("operation") != "frames":
            return
        raw_req = os.path.join(os.fspath(out_dir), "inputs", "request.json")
        if not os.path.isfile(raw_req):
            return
        out_path = Path(out_dir)
        req_path = control.safe_inputs_child(out_path, "request.json")
        if req_path is None:
            return
        raw, bad = _safe_read_json_dict(req_path)
        if bad or raw is None or raw.get("drain_only"):
            return
        if raw.get("operation", "pipeline") != "pipeline":
            return
        if not _has_frame_failures_state(out_path):
            return
        pinned, pin_bad = _validate_and_pin_request(raw, record, allow_frame_failure_downgrade=True)
        if pin_bad or pinned is None:
            return
        try:
            write_json(req_path, pinned)
        except (OSError, NotImplementedError):
            pass

    def launch(self, record, request, env):
        with self.lock:
            op_id = record.get("operation_id") or uuid.uuid4().hex
            record["operation_id"] = op_id
            record.pop("orphan_lock_unkeyed", None)
            run_state = RunState(op_id)
            worker_lock_handle = self._pending_worker_locks.pop(record["id"], None)
            try:
                if record.get("output_dir"):
                    control.unlink_control_file(record["output_dir"])
                self._run_states[record["id"]] = run_state
                self.remember_secrets(env)
                thread = threading.Thread(
                    target=self.run,
                    args=(record, request, dict(env), run_state),
                    kwargs={"worker_lock_handle": worker_lock_handle},
                    daemon=True,
                )
                thread.start()
                worker_lock_handle = None
            except Exception as exc:
                if self._run_states.get(record["id"]) is run_state:
                    self._run_states.pop(record["id"], None)
                record.update(status="failed", error=self.redact(f"{type(exc).__name__}: {exc}"))
                for field in ("restart_prev_operation", "restart_prev_status", "restart_prev_error", "restart_staged_frame_revision"):
                    record.pop(field, None)
                try:
                    if record.get("output_dir"):
                        self._restore_drain_operation_if_needed(record["output_dir"], record, persist_record=self.save)
                    self._persist_settled_summary_fields(record, require_state_file=bool(record.get("state_seeded")))
                    try:
                        self.save(record)
                    except OSError:
                        pass
                finally:
                    self._record_generation[record["id"]] = self._record_generation.get(record["id"], 0) + 1
                    self.invalidate_summary_cache(record["id"])
                raise
            finally:
                if worker_lock_handle is not None:
                    try:
                        worker_lock_handle.close()
                    except OSError:
                        pass

    def _persist_settled_summary_fields(self, record, *, require_state_file: bool = False):
        try:
            prev_has_unsettled = bool(record.get("has_unsettled_tasks"))
            summary = self._compute_disk_summary(record, check_legacy_untracked=False)
            record["title"] = summary["title"]
            record["progress_summary"] = dict(summary["progress"])
            record["frames_total"] = summary["progress"]["frames_total"]
            record["clips_total"] = summary["progress"]["clips_total"]
            record["cost_cny"] = summary["cost_cny"]
            record["has_unsettled_tasks"] = summary["has_unsettled_tasks"]
            state_unreadable = bool(summary["state_unreadable"] or record.get("error_code") == "rollback_failed")
            check_missing = bool(require_state_file or (prev_has_unsettled and not summary["has_unsettled_tasks"]))
            if (
                check_missing
                and not state_unreadable
                and not record.get("demo")
                and record.get("output_dir")
                and _missing_expected_state_file(
                    Path(record["output_dir"]),
                    record,
                    require_operation_files=bool(require_state_file or prev_has_unsettled),
                )
                is not None
            ):
                state_unreadable = True
            record["state_unreadable"] = state_unreadable
            record["billing_complete"] = summary["billing_complete"] and not state_unreadable
        except Exception:
            record["state_unreadable"] = True
            record["billing_complete"] = False

    def _finalize_run_locked(
        self, identifier, record, request, run_state, child, cleanup_failed,
        worker_lock_handle=None, *, retain_worker_lock=None,
    ):
        if child is not None and self.children.get(identifier) is child:
            self.children.pop(identifier, None)
        if cleanup_failed and child is not None:
            self._uncleaned_children[identifier] = child
        keep_lock = cleanup_failed if retain_worker_lock is None else bool(retain_worker_lock)
        if keep_lock and worker_lock_handle is not None:
            self._release_uncleaned_worker_lock(identifier)
            self._uncleaned_worker_locks[identifier] = worker_lock_handle
            worker_lock_handle = None
        elif not keep_lock:
            self._release_uncleaned_worker_lock(identifier)
        if not cleanup_failed:
            self._uncleaned_children.pop(identifier, None)
            record.pop("pid", None)
            record.pop("pid_identity", None)
            record.pop("stop_requested", None)
        record.pop("orphan_lock_unkeyed", None)
        record.pop("restart_prev_operation", None)
        record.pop("restart_prev_status", None)
        record.pop("restart_prev_error", None)
        has_sub_unknown = False
        try:
            if not cleanup_failed and request.get("_restore_operation") and record.get("output_dir"):
                self._restore_drain_operation_if_needed(
                    Path(record["output_dir"]), record, request, persist_record=self.save
                )
            self._persist_settled_summary_fields(
                record,
                require_state_file=bool(child is not None or record.get("state_seeded")),
            )
            try:
                self.save(record)
            except OSError:
                pass
            self._record_generation[identifier] = self._record_generation.get(identifier, 0) + 1
            self.invalidate_summary_cache(identifier)
            if record.get("output_dir") and not record.get("demo"):
                try:
                    out_p = Path(record["output_dir"])
                    if out_p.is_dir():
                        blk_now, _ = unsettled_tasks(out_p, record.get("kind", "film"))
                        has_sub_unknown = any(b.get("state") == "submission_unknown" for b in blk_now)
                except Exception:
                    pass
        finally:
            if worker_lock_handle is not None:
                try:
                    child_poll = getattr(child, "poll", None)
                    child_exited = child is None or (child_poll() is not None if callable(child_poll) else True)
                    if os.name != "nt" and not cleanup_failed and child_exited:
                        control.clear_posix_worker_lock_meta(worker_lock_handle.fileno())
                    worker_lock_handle.close()
                except OSError:
                    pass
            run_state.outcome = RunOutcome(
                identifier,
                record["status"],
                run_state.operation_id,
                error=record.get("error"),
                cleanup_failed=cleanup_failed,
                has_unsettled_tasks=bool(record.get("has_unsettled_tasks")),
                state_unreadable=bool(record.get("state_unreadable")),
                has_submission_unknown=has_sub_unknown,
            )
            run_state.event.set()
            if self._run_states.get(identifier) is run_state:
                self._run_states.pop(identifier, None)

    def _sync_completed_outputs_on_zero_exit(self, request, record, lang, *, best_effort=False):
        try:
            pinned, pin_bad = _validate_and_pin_request(request, record)
            if pin_bad or pinned is None:
                raise OSError("Request does not match job record")
            request = pinned
            if not request["demo"] and request["kind"] == "one":
                from . import segments
                out = Path(record["output_dir"])
                state_path = control.safe_output_child(out, "state.json")
                if state_path is None:
                    raise OSError("Unsafe state.json path")
                if not best_effort or ((out / "clip.mp4").is_file() and state_path.is_file()):
                    state, st_bad = _safe_read_state_json_dict(state_path)
                    if st_bad or state is None:
                        raise OSError("Unreadable state.json")
                    amount = frames.finite_nonnegative_number(state.get("cny"))
                    gpu_seconds = frames.finite_nonnegative_number(state.get("run_s"))
                    cost_label = f"¥{amount}" if amount is not None and state.get("billing_complete", True) is True else "—"
                    rep_text = message("one_report", lang, path=out / "clip.mp4", cost=cost_label, gpu=gpu_seconds if gpu_seconds is not None else "—",
                                       checks=json.dumps(state.get("subtitles", message("unchecked", lang)), ensure_ascii=False, indent=2))
                    safe_rep = segments.is_safe_output_artifact_path(out, "report.md")
                    if safe_rep is None:
                        raise OSError("Unsafe report.md path")
                    control.atomic_write_text_safe(safe_rep, self.redact(rep_text))
            restore_edit_name = _drain_restore_edit_name(request.get("_restore_operation"))
            if request["kind"] == "film" and request.get("drain_only") and restore_edit_name is not None:
                out = Path(record["output_dir"])
                restore_edit, restore_bad = _read_drain_restore_edit(out, restore_edit_name)
                if restore_bad or (restore_edit is not None and not restore_edit.get("applied")):
                    return "paused"
            if request["kind"] == "film" and request.get("operation", "pipeline") == "pipeline":
                from .storyboard import review_state
                out = Path(record["output_dir"])
                dirty_now = review_state(out, strict=True).get("dirty_segments") or []
                drain_blocks_assembly = bool(
                    request.get("drain_only")
                    and (
                        (request.get("redo") and not request.get("reset_applied"))
                        or request.get("drain_no_assemble")
                        or bool(dirty_now)
                    )
                )
                if drain_blocks_assembly:
                    return "paused"
                st_path = control.safe_output_child(out, "state.json")
                if st_path is None:
                    raise OSError("Unsafe state.json path")
                st_doc, st_bad = _safe_read_state_json_dict(st_path)
                if st_bad or (not request["demo"] and st_doc is None):
                    raise OSError("Unreadable state.json")
                st_doc = st_doc or {}
                if st_doc.get("frame_failures"):
                    if record.get("status") == "pausing" or request.get("drain_only"):
                        return "paused"
                    if not best_effort:
                        req_path = control.safe_inputs_child(out, "request.json")
                        if req_path is None:
                            raise OSError("Unsafe request.json path")
                        downgraded, bad_request = _load_validated_request(out, record)
                        if bad_request or downgraded is None:
                            raise OSError("Unreadable request.json during frame failure downgrade")
                        downgraded["operation"] = "frames"
                        candidate = dict(record)
                        candidate["operation"] = "frames"
                        self.save(candidate)
                        try:
                            write_json(req_path, downgraded)
                        except BaseException:
                            try:
                                self.save(record)
                            except OSError:
                                pass
                            raise
                        request["operation"] = "frames"
                        record["operation"] = "frames"
                    return "succeeded"
                if not best_effort or (out / "film.mp4").is_file():
                    review = review_state(out, strict=True)
                    review["dirty_segments"] = []
                    write_json(out / "inputs" / "review.json", review)
                    from .segments import record_assembly
                    record_assembly(request)
                return "succeeded"
            if (
                request["kind"] == "film"
                and request.get("operation") == "frames"
                and (record.get("status") == "pausing" or request.get("drain_only"))
            ):
                out = Path(record["output_dir"])
                st_path = control.safe_output_child(out, "state.json")
                if st_path is None:
                    return "paused"
                st_doc, st_bad = _safe_read_state_json_dict(st_path)
                if st_bad or (st_doc or {}).get("frame_failures"):
                    return "paused"
            return "succeeded"
        except Exception:
            if best_effort:
                return None
            raise

    def run(self, record, request, env, run_state=None, *, worker_lock_handle=None):
        identifier, lang = record["id"], record["lang"]
        with self.lock:
            if run_state is None:
                op_id = record.get("operation_id") or uuid.uuid4().hex
                record["operation_id"] = op_id
                record.pop("orphan_lock_unkeyed", None)
                run_state = RunState(op_id)
                self._run_states[identifier] = run_state
        child = None
        log_reader = None
        lock_handle = worker_lock_handle
        local_cleanup_failed = False
        local_cleanup_error = None
        exit_code = None
        run_exception = None
        settled_in_lock = False
        try:
            self.append_job_log(
                identifier,
                message("started", lang, kind=record["kind"], mode=message("demo" if record["demo"] else "live", lang), path=record["output_dir"]) + "\n",
                record=record,
            )
            env.update(H3_REWRITER="llm", H3_LANG=lang, H3_SKIP_DOTENV="1",
                       PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
            with self.lock:
                if record.get("operation_id") != run_state.operation_id:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
                        lock_handle = None
                    run_state.outcome = RunOutcome(identifier, "stopped", run_state.operation_id)
                    run_state.event.set()
                    if self._run_states.get(identifier) is run_state:
                        self._run_states.pop(identifier, None)
                    settled_in_lock = True
                    return
                if record.get("status") == "stopping":
                    record.update(status="stopped", error=None)
                    self.append_job_log(identifier, message("job_stopped_logged", lang) + "\n", record=record)
                    handed, lock_handle = lock_handle, None
                    self._finalize_run_locked(identifier, record, request, run_state, None, False, worker_lock_handle=handed)
                    settled_in_lock = True
                    return
                if self.closing:
                    record.update(status="interrupted", error=message("interrupted", lang))
                    handed, lock_handle = lock_handle, None
                    self._finalize_run_locked(identifier, record, request, run_state, None, False, worker_lock_handle=handed)
                    settled_in_lock = True
                    return
                if record.get("status") == "pausing":
                    record.update(status="paused", error=None)
                    self.append_job_log(identifier, message("job_paused_logged", lang) + "\n", record=record)
                    handed, lock_handle = lock_handle, None
                    self._finalize_run_locked(identifier, record, request, run_state, None, False, worker_lock_handle=handed)
                    settled_in_lock = True
                    return
                start = subprocess.Popen
                if os.name == "nt":
                    from .processes import start_windows_child
                    start = start_windows_child
                popen_extra = {}
                if lock_handle is None and record.get("output_dir"):
                    try:
                        lock_handle = _acquire_posix_worker_lock(record["output_dir"])
                    except BlockingIOError as exc:
                        raise RuntimeError(message("alive", lang, pid=record.get("pid") or identifier)) from exc
                if lock_handle is not None and os.name != "nt":
                    popen_extra["pass_fds"] = (lock_handle.fileno(),)
                auth_op = (
                    "pipeline"
                    if record.get("kind") == "one"
                    else str(record.get("operation") or request.get("operation") or "pipeline")
                )
                child_env = {
                    **env,
                    "H3_WORKBENCH_WORKER": "1",
                    "H3_WORKBENCH_OPERATION_ID": run_state.operation_id,
                    "H3_WORKBENCH_OUTPUT_DIR": str(record["output_dir"]),
                    "H3_WORKBENCH_KIND": str(record["kind"]),
                    "H3_WORKBENCH_DEMO": "1" if record.get("demo") else "0",
                    "H3_WORKBENCH_OPERATION": auth_op,
                }
                if record.get("demo"):
                    for sec_key in list(child_env):
                        if sec_key in SECRET_NAMES or sec_key.endswith(("_API_KEY", "_SECRET", "_AUTH_TOKEN", "_OAUTH_TOKEN")):
                            child_env.pop(sec_key, None)
                if request.get("drain_only"):
                    child_env["H3_DRAIN_ONLY"] = "1"
                else:
                    child_env.pop("H3_DRAIN_ONLY", None)
                if request.get("drain_no_assemble"):
                    child_env["H3_WORKBENCH_DRAIN_NO_ASSEMBLE"] = "1"
                else:
                    child_env.pop("H3_WORKBENCH_DRAIN_NO_ASSEMBLE", None)
                child = start(command(request, self.root), cwd=self.root, env=child_env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                              start_new_session=(os.name != "nt"), **popen_extra)
                self.children[identifier] = child
                if lock_handle is not None and os.name != "nt":
                    control.write_posix_worker_lock_meta(lock_handle.fileno(), {
                        "source": "workbench", "operation_id": run_state.operation_id,
                        "pgid": child.pid, "pid": child.pid,
                    })
                pid_id = capture_process_identity(child.pid)
                record.pop("restart_prev_operation", None)
                record.pop("restart_prev_status", None)
                record.pop("restart_prev_error", None)
                record.update(status="running", pid=child.pid)
                if pid_id and pid_id != "inaccessible":
                    record["pid_identity"] = pid_id
                else:
                    record.pop("pid_identity", None)
                self.save(record)
                if os.name != "nt":
                    threading.Thread(target=stop_posix_descendants_on_exit, args=(child,), daemon=True).start()

            def _drain_stdout():
                stream = getattr(child, "stdout", None)
                if stream is None:
                    return
                try:
                    line_limit = 65536
                    discarding = False
                    while line := stream.readline(line_limit):
                        ends_line = line.endswith("\n")
                        if discarding:
                            discarding = not ends_line
                            continue
                        if ends_line or len(line) < line_limit:
                            self.append_job_log(identifier, line, record=record)
                            continue
                        with self._secrets_lock:
                            redactions = sorted(self.secrets, key=len, reverse=True)
                        # Look ahead to redact values that cross the truncation boundary.
                        overlap = stream.readline(max(map(len, redactions), default=1))
                        if overlap and redactions:
                            combined = line + overlap
                            parts = []
                            cursor = 0
                            for match in re.finditer("|".join(map(re.escape, redactions)), combined):
                                if match.start() >= line_limit:
                                    break
                                parts.extend((combined[cursor:match.start()], "[REDACTED]"))
                                cursor = match.end()
                            parts.append(combined[cursor:line_limit])
                            line = "".join(parts)
                        self.append_job_log(identifier, line + " [truncated]\n", record=record)
                        discarding = bool(overlap and not overlap.endswith("\n"))
                except Exception:
                    pass
                finally:
                    close = getattr(stream, "close", None)
                    if callable(close):
                        try:
                            close()
                        except OSError:
                            pass

            reader = threading.Thread(target=_drain_stdout, daemon=True)
            reader.start()
            log_reader = reader
            exit_code = child.wait()
        except Exception as exc:
            run_exception = exc
        finally:
            if child is not None:
                try:
                    stop_child(child)
                except Exception as exc:
                    local_cleanup_failed = True
                    local_cleanup_error = self.redact(
                        message(
                            "job_stop_cleanup_failed",
                            lang,
                            pid=record.get("pid") or identifier,
                            detail=f"{type(exc).__name__}: {exc}",
                        )
                    )
                if log_reader is not None:
                    log_reader.join(timeout=2.0)
                else:
                    stream = getattr(child, "stdout", None)
                    close = getattr(stream, "close", None)
                    if callable(close):
                        try:
                            close()
                        except OSError:
                            pass

            if not settled_in_lock:
                with self.lock:
                    cleanup_failed = bool(local_cleanup_failed or run_state.cleanup_failed)
                    cleanup_err = run_state.cleanup_error or local_cleanup_error
                    if record.get("operation_id") != run_state.operation_id:
                        if child is not None and self.children.get(identifier) is child:
                            self.children.pop(identifier, None)
                        if lock_handle is not None:
                            try:
                                lock_handle.close()
                            except OSError:
                                pass
                            lock_handle = None
                        run_state.outcome = RunOutcome(
                            identifier,
                            "failed" if cleanup_failed else "stopped",
                            run_state.operation_id,
                            error=cleanup_err if cleanup_failed else None,
                            cleanup_failed=cleanup_failed,
                        )
                        run_state.event.set()
                        if self._run_states.get(identifier) is run_state:
                            self._run_states.pop(identifier, None)
                    else:
                        is_stopping = record.get("status") == "stopping"
                        if not cleanup_failed:
                            if is_stopping and not self.closing and exit_code == 0 and run_exception is None:
                                self._sync_completed_outputs_on_zero_exit(request, record, lang, best_effort=True)
                            if os.name != "nt" and record.get("output_dir") and (child is not None or lock_handle is not None):
                                closed_lock = lock_handle is not None
                                if lock_handle is not None:
                                    try:
                                        lock_handle.close()
                                    except OSError:
                                        pass
                                    lock_handle = None
                                lock_state = probe_worker_lock(record["output_dir"])
                                if closed_lock and lock_state == "unlocked":
                                    # Reacquire before finalizing so clearing metadata cannot race a new owner.
                                    try:
                                        lock_handle = _acquire_posix_worker_lock(record["output_dir"], create=False)
                                    except FileNotFoundError:
                                        pass
                                    except BlockingIOError:
                                        lock_state = "held"
                                    except OSError:
                                        lock_state = "unreadable"
                                if lock_state != "unlocked":
                                    cleanup_failed = True
                                    local_cleanup_failed = True
                                    lock_error = (
                                        "POSIX worker.lock is still held by a detached child process"
                                        if lock_state == "held" else "Could not verify release of POSIX worker.lock"
                                    )
                                    cleanup_err = self.redact(
                                        message(
                                            "job_stop_cleanup_failed",
                                            lang,
                                            pid=record.get("pid") or identifier,
                                            detail=lock_error,
                                        )
                                    )
                        if cleanup_failed:
                            record.update(status="failed", error=cleanup_err, cleanup_failed=True)
                        elif is_stopping:
                            record.update(status="stopped", error=None)
                            self.append_job_log(identifier, message("job_stopped_logged", lang) + "\n", record=record)
                        elif self.closing:
                            record.update(status="interrupted", error=message("interrupted", lang))
                        elif exit_code == EXIT_CODE_PAUSED:
                            record.update(status="paused", error=None)
                            self.append_job_log(identifier, message("job_paused_logged", lang) + "\n", record=record)
                        elif run_exception is not None:
                            detail = self.redact(f"{type(run_exception).__name__}: {run_exception}")
                            record.update(status="failed", error=detail)
                            self.append_job_log(identifier, detail + "\n", record=record)
                        elif exit_code == 0:
                            try:
                                settled_status = self._sync_completed_outputs_on_zero_exit(request, record, lang, best_effort=False)
                                if settled_status == "paused":
                                    record.update(status="paused", error=None)
                                    self.append_job_log(identifier, message("job_paused_logged", lang) + "\n", record=record)
                                else:
                                    record.update(status="succeeded", error=None)
                            except Exception as post_exc:
                                detail = self.redact(f"{type(post_exc).__name__}: {post_exc}")
                                record.update(status="failed", error=detail)
                                self.append_job_log(identifier, detail + "\n", record=record)
                        else:
                            detail = self.redact(f"RuntimeError: {message('exit', lang, code=exit_code)}")
                            record.update(status="failed", error=detail)
                            self.append_job_log(identifier, detail + "\n", record=record)

                        handed, lock_handle = lock_handle, None
                        self._finalize_run_locked(
                            identifier, record, request, run_state, child, cleanup_failed,
                            worker_lock_handle=handed, retain_worker_lock=bool(local_cleanup_failed),
                        )
            if lock_handle is not None:
                try:
                    lock_handle.close()
                except OSError:
                    pass

    def close(self):
        with self.lock:
            self.closing = True
            self._log_cursor_anchors.clear()
            children = {id(child): (child, None) for child in self.children.values()}
            for identifier, child in self._uncleaned_children.items():
                children.setdefault(id(child), (child, dict(self.records.get(identifier) or {})))
            lock_handles = list(self._uncleaned_worker_locks.values()) + list(self._pending_worker_locks.values())
            self._uncleaned_worker_locks.clear()
            self._pending_worker_locks.clear()
        for child, record in children.values():
            try:
                if record is not None and os.name != "nt" and child.poll() is not None and not (
                    _pid_identity_matches(child.pid, record.get("pid_identity"))
                    or _verify_posix_lock_group_ownership(
                        record.get("output_dir"), child.pid, _expected_orphan_lock_op(record),
                    )
                ):
                    continue
                stop_child(child)
            except Exception:
                pass
        for handle in lock_handles:
            try:
                handle.close()
            except OSError:
                pass
