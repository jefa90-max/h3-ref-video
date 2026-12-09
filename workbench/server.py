"""Loopback-only Flask endpoints with optional private, local .env persistence."""
import ctypes
import json
import ntpath
import math
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

from flask import Flask, Request, jsonify, request, send_file, render_template
from flask.json.provider import DefaultJSONProvider
from werkzeug.exceptions import BadRequest, HTTPException

from h3ref import colab_runtime, config, control, film
from h3ref.i18n import use_lang
from .i18n import InputError, message
from .inputs import (
    array, has_alternate_drain_work, invalid, needed_video_providers,
    resumable_comfyui_state, text, verify_image, video_provider_missing_keys,
)
from .jobs import (
    ARTIFACT_TYPES,
    ControlWriteError,
    DeleteBlockedError,
    DeleteIOError,
    JobControlStateError,
    JobLogUnsafeError,
    Jobs,
    OperationMismatchError,
)
from .settings import save_env
from .references import bind_references, describe_references, project_prefill, valid_prefill_request
from .directories import choose_output_folder, saved_output_root, save_output_root


class JSONNestingError(ValueError):
    pass


MAX_JSON_DEPTH = 64


def _check_json_depth(value):
    if isinstance(value, (bytes, bytearray)):
        value = value.decode(json.detect_encoding(value))
    depth = 0
    in_string = escaped = False
    for char in value:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise JSONNestingError("JSON nesting depth exceeded")
        elif char in "]}":
            if depth > 0:
                depth -= 1


def _check_json_strings(value):
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, entry in value.items():
            _check_json_strings(key)
            _check_json_strings(entry)
    elif isinstance(value, list):
        for entry in value:
            _check_json_strings(entry)


class WorkbenchJSONProvider(DefaultJSONProvider):
    def loads(self, value, **kwargs):
        _check_json_depth(value)
        try:
            parsed = super().loads(value, **kwargs)
            _check_json_strings(parsed)
            return parsed
        except RecursionError as exc:
            raise JSONNestingError("JSON nesting depth exceeded") from exc


class WorkbenchRequest(Request):
    def on_json_loading_failed(self, error):
        if isinstance(error, JSONNestingError):
            raise error
        return super().on_json_loading_failed(error)

KEYS = ("RUNNINGHUB_API_KEY", "COMFYUI_API_KEY", "APIMART_API_KEY", "LLM_API_KEY", "GEMINI_API_KEY")
FIELDS = (*KEYS, "VIDEO_PROVIDER", "COMFYUI_URL", "COMFYUI_CONCURRENCY", "COMFYUI_PRESET", "COMFYUI_RESOLUTION", "COMFYUI_UPSCALE",
          "COLAB_GPU", "COLAB_AUTO_START",
          "LLM_PROVIDER", "LLM_BASE_URL", "LLM_MODEL", "LLM_COMPOSITION_MODEL", "LLM_REWRITE_MODEL",
          "GEMINI_MODEL", "GEMINI_COMPOSITION_MODEL", "GEMINI_REWRITE_MODEL")

JOB_PROBLEM_ENDPOINTS = frozenset({
    "pause_job",
    "stop_job",
    "delete_job",
    "open_job_folder",
    "job_prefill",
    "job_logs",
    "resume_job",
    "unlock_frame",
    "configure",
})
_JOB_PROBLEM_PATH_RE = re.compile(
    r"^/api/(?:config|jobs/[^/]+(?:/(?:pause|stop|open-folder|prefill|logs|resume|frames/[^/]+/unlock))?)$"
)
_LOG_DECIMAL_RE = re.compile(r"^[0-9]{1,18}$")
_MACOS_BLOCKED_SUFFIXES = frozenset({
    ".app", ".bundle", ".framework", ".pkg", ".workflow", ".action", ".prefpane", ".command", ".appex",
})


_WINDOWS_LOCAL_VERBATIM_DRIVE_RE = re.compile(r"^(?:\\\\\?|\\\?\?)\\([A-Za-z]:)(?:\\(.*))?$")
_WINDOWS_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_WINDOWS_NT_NAMESPACE_RE = re.compile(r"^\\(?:device|global\?\?|dosdevices|basenamedobjects)(?:\\|$)", re.I)


def _is_windows() -> bool:
    return os.name == "nt"


def _is_windows_remote_drive(path_str: str) -> bool:
    if os.name != "nt" or not _WINDOWS_DRIVE_ABS_RE.match(path_str):
        return False
    from ctypes import wintypes

    drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    return drive_type(path_str[:2] + "\\") == 4


def _parse_safe_windows_reparse_target(raw_target: str, link_path: Path) -> Path | None:
    """Return local target Path if safe, or None for UNC, device/NT namespaces, or empty targets."""
    if not isinstance(raw_target, str) or not raw_target:
        return None
    norm = raw_target.replace("/", "\\")
    if ".." in norm.split("\\"):
        return None
    local_verbatim = _WINDOWS_LOCAL_VERBATIM_DRIVE_RE.match(norm)
    if local_verbatim:
        drive, rest = local_verbatim.group(1), local_verbatim.group(2) or ""
        norm = f"{drive}\\{rest}"
        return None if _is_windows_remote_drive(norm) else Path(norm)
    if norm.startswith("\\\\") or norm.upper().startswith("\\??\\") or _WINDOWS_NT_NAMESPACE_RE.match(norm):
        return None
    if os.name == "nt" and norm.startswith("\\"):
        return None
    if _WINDOWS_DRIVE_REL_RE.match(raw_target):
        return None
    if _WINDOWS_DRIVE_ABS_RE.match(raw_target) or Path(raw_target).is_absolute():
        candidate = Path(raw_target)
    else:
        candidate = Path(os.path.normpath(str(link_path.parent / raw_target)))
    if str(candidate).replace("/", "\\").startswith("\\\\") or _is_windows_remote_drive(str(candidate)):
        return None
    return candidate


def _has_unsafe_windows_reparse_ancestor(raw_out: Path, max_hops: int = 16) -> bool:
    """Iteratively check Windows ancestor junctions/symlinks for UNC, device targets, cycles, or depth overflow."""
    cur = raw_out
    visited: set[str] = {str(cur).lower()}
    hops = 0
    while True:
        rewritten = False
        for ancestor in reversed(cur.parents):
            if not ancestor.name:
                continue
            if not control.is_reparse_or_symlink(ancestor):
                continue
            hops += 1
            if hops > max_hops:
                return True
            try:
                raw_target = os.readlink(ancestor)
            except OSError:
                return True
            target_path = _parse_safe_windows_reparse_target(raw_target, ancestor)
            if target_path is None:
                return True
            try:
                tail = cur.relative_to(ancestor)
            except ValueError:
                return True
            next_cur = target_path / tail if str(tail) not in ("", ".") else target_path
            key = str(next_cur).lower()
            if key in visited:
                return True
            visited.add(key)
            cur = next_cur
            rewritten = True
            break
        if not rewritten:
            return False


class _UnsafeExplorerPath(PermissionError):
    pass


def _open_windows_explorer(resolved_str: str) -> None:
    if os.name != "nt":  # Existing route tests simulate Windows on POSIX.
        os.startfile(resolved_str, "explore")
        return
    _open_pinned_windows_explorer(resolved_str, ctypes.WinDLL("kernel32", use_last_error=True))


def _open_pinned_windows_explorer(resolved_str: str, kernel) -> None:
    from ctypes import wintypes

    create_file = kernel.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    file_info = kernel.GetFileInformationByHandleEx
    file_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    file_info.restype = wintypes.BOOL
    final_path = kernel.GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    drive_type = kernel.GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    if not re.match(r"^[A-Za-z]:\\", resolved_str) or drive_type(resolved_str[:3]) == 4:
        raise _UnsafeExplorerPath(resolved_str)
    handles = []
    try:
        from pathlib import PureWindowsPath

        target = PureWindowsPath(resolved_str)
        for directory in reversed((target, *target.parents)):
            if directory == directory.parent and directory != target:
                continue
            # FILE_READ_ATTRIBUTES | FILE_TRAVERSE makes Windows enforce share read/write only.
            handle = create_file(str(directory), 0xA0, 3, None, 3, 0x02200000, None)
            if not handle or handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
            attributes_and_tag = (wintypes.DWORD * 2)()
            if not file_info(handle, 9, attributes_and_tag, ctypes.sizeof(attributes_and_tag)):
                raise ctypes.WinError(ctypes.get_last_error())
            attributes, reparse_tag = attributes_and_tag
            if not attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                raise _UnsafeExplorerPath(str(directory))
            if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                # IO_REPARSE_TAG_CLOUD through IO_REPARSE_TAG_CLOUD_F vary in bits 12–15.
                if reparse_tag & ~0xF000 != 0x9000001A:
                    raise _UnsafeExplorerPath(str(directory))
        path_buffer = ctypes.create_unicode_buffer(32768)
        size = final_path(handles[-1], path_buffer, len(path_buffer), 0)
        if not 0 < size < len(path_buffer):
            raise _UnsafeExplorerPath(resolved_str)
        full_path = path_buffer.value
        if not re.match(r"^\\\\\?\\[A-Za-z]:\\", full_path):
            raise _UnsafeExplorerPath(full_path)
        canonical = full_path[4:]
        if drive_type(canonical[:3]) == 4 or ntpath.normcase(canonical) != ntpath.normcase(str(target)):
            raise _UnsafeExplorerPath(canonical)
        # Explorer dispatch is asynchronous. Handles protect the path through startfile's return.
        os.startfile(canonical, "explore")
    finally:
        for handle in reversed(handles):
            close_handle(handle)


def _artifact_relative_path(source: Path, root: Path) -> Path:
    try:
        return source.relative_to(root)
    except ValueError:
        if sys.platform != "darwin":
            raise
        # On a case-insensitive volume realpath may preserve the caller's casing.
        root_parts = len(root.parts)
        if len(source.parts) <= root_parts:
            raise
        parent = source.parents[len(source.parts) - root_parts - 1]
        if control._has_symlink_ancestor(parent) or not parent.samefile(root):
            raise
        return source.relative_to(parent)


def create_app(storage=None, env_path=None):
    root = config.ROOT
    storage = Path(storage or root / ".workbench").resolve()
    app = Flask(__name__, static_folder="static")
    app.json = WorkbenchJSONProvider(app)
    app.request_class = WorkbenchRequest
    app.config.update(MAX_CONTENT_LENGTH=32 * 1024 * 1024, TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"])
    jobs = Jobs(root, storage)
    runtime = colab_runtime.ColabRuntimeManager(storage, redactor=jobs.redact)
    folder_picker_lock = threading.Lock()
    env_path = Path(env_path or root / ".env")
    app.extensions["jobs"] = jobs
    app.extensions["colab_runtime"] = runtime
    env = config.load_server_env(env_path)
    env["H3_REWRITER"] = "llm"
    env.setdefault("LLM_BASE_URL", config.LLM_DEFAULTS["apimart"]["base_url"])
    env.setdefault("LLM_MODEL", config.LLM_DEFAULTS["apimart"]["model"])
    if env.get("LLM_PROVIDER", "").strip().lower() not in ("", *config.LLM_DEFAULTS):
        env["LLM_PROVIDER"] = "apimart"
    if env.get("VIDEO_PROVIDER", "").strip().lower() not in ("", *config.VIDEO_PROVIDERS):
        env["VIDEO_PROVIDER"] = "runninghub"
    if env.get("COMFYUI_PRESET", "").strip().lower() not in ("", *config.COMFY_PRESETS):
        env["COMFYUI_PRESET"] = "full20"
    if env.get("COMFYUI_RESOLUTION", "").strip().lower() not in ("", *config.COMFY_RESOLUTIONS):
        env["COMFYUI_RESOLUTION"] = "768p"
    if env.get("COMFYUI_UPSCALE", "").strip().lower() not in ("", "0", "1", "true", "false", "yes", "no", "on", "off"):
        env["COMFYUI_UPSCALE"] = "0"
    if env.get("COLAB_GPU", "").strip().upper() not in ("", *config.COLAB_GPUS):
        env["COLAB_GPU"] = "G4"
    if env.get("COLAB_AUTO_START", "").strip().lower() not in ("", "0", "1", "true", "false", "yes", "no", "on", "off"):
        env["COLAB_AUTO_START"] = "0"
    try:
        parsed_comfy_urls = config.parse_endpoint_urls(env.get("COMFYUI_URL", ""), "COMFYUI_URL")
    except ValueError:
        parsed_comfy_urls = []
    for slot_name in colab_runtime.MANAGED_SLOTS:
        saved_node = runtime.remembered_node(slot_name)
        if saved_node and saved_node.get("url") and not colab_runtime.ColabRuntimeManager._node_key_matches(
            saved_node, env.get("COMFYUI_API_KEY", "")
        ):
            parsed_comfy_urls = colab_runtime.merge_ephemeral_url(parsed_comfy_urls, saved_node["url"], None)
    saved_sec_ok = runtime.remembered_node("secondary", api_key=env.get("COMFYUI_API_KEY", ""))
    if saved_sec_ok and saved_sec_ok.get("url") and saved_sec_ok["url"] not in parsed_comfy_urls:
        parsed_comfy_urls.append(saved_sec_ok["url"])
    env["COMFYUI_URL"] = config.format_endpoint_urls(parsed_comfy_urls)
    raw_comfy_conc = env.get("COMFYUI_CONCURRENCY", "").strip()
    if raw_comfy_conc:
        try:
            config._parse_positive_int(raw_comfy_conc, "COMFYUI_CONCURRENCY")
        except ValueError:
            env["COMFYUI_CONCURRENCY"] = ""
    config.llm_settings(env)
    config.video_settings(env)
    jobs.remember_secrets(env)

    def sync_ephemeral_url(slot, old_url, new_url):
        saved_node = runtime.remembered_node(slot) if new_url else None
        norm_new = str(new_url or "").strip().rstrip("/")
        saved_matches_new = bool(
            norm_new
            and saved_node
            and str(saved_node.get("url") or "").strip().rstrip("/") == norm_new
        )
        with jobs.lock:
            mem_add = new_url if (
                saved_matches_new
                and colab_runtime.ColabRuntimeManager._node_key_matches(saved_node, env.get("COMFYUI_API_KEY", ""))
            ) else None
            try:
                cur_urls = config.parse_endpoint_urls(env.get("COMFYUI_URL", ""), "COMFYUI_URL")
            except ValueError:
                cur_urls = []
            merged = colab_runtime.merge_ephemeral_url(cur_urls, old_url, mem_add)
            formatted = config.format_endpoint_urls(merged)
            if formatted != env.get("COMFYUI_URL", ""):
                env["COMFYUI_URL"] = formatted
            if env_path.is_file():
                disk_file = config.read_env_file(env_path)
                disk_key = (
                    disk_file["COMFYUI_API_KEY"]
                    if "COMFYUI_API_KEY" in disk_file
                    else config.load_server_env(env_path).get("COMFYUI_API_KEY", "")
                )
                disk_add = new_url if (
                    saved_matches_new
                    and colab_runtime.ColabRuntimeManager._node_key_matches(saved_node, disk_key)
                ) else None
                try:
                    disk_urls = config.parse_endpoint_urls(disk_file.get("COMFYUI_URL", ""), "COMFYUI_URL")
                except ValueError:
                    disk_urls = None
                if disk_urls is not None:
                    disk_merged = colab_runtime.merge_ephemeral_url(disk_urls, old_url, disk_add)
                    disk_formatted = config.format_endpoint_urls(disk_merged)
                    if disk_formatted != disk_file.get("COMFYUI_URL", ""):
                        save_env(env_path, {"COMFYUI_URL": disk_formatted})

    runtime.set_url_change_callback(sync_ephemeral_url)

    def current_runtime_env():
        with jobs.lock:
            return dict(env)

    def ensure_keepalive_monitor():
        runtime.start_keepalive_monitor(current_runtime_env, local_busy_provider=jobs.has_active_work)

    orig_jobs_close = jobs.close

    def close_with_runtime():
        runtime.close()
        orig_jobs_close()

    jobs.close = close_with_runtime

    def ensure_video_runtime(job_request, job_env):
        video_providers = needed_video_providers(job_request, job_env)
        if "comfyui" not in video_providers:
            return
        allow_partial_drain = has_alternate_drain_work(job_request, video_providers, job_env)
        lang = job_request.get("lang") or language()
        env_with_lang = {**job_env, "H3_LANG": lang}
        with use_lang(lang):
            vcfg_invalid = False
            runtime_env = env_with_lang
            try:
                vcfg = config.video_settings(env_with_lang)
            except ValueError:
                if not job_request.get("drain_only"):
                    raise
                vcfg_invalid = True
                runtime_env = config.drain_video_env(env_with_lang)
                vcfg = {**config.video_settings(runtime_env), "colab_auto_start": False}
            saved_resume_urls, needs_pool_url = resumable_comfyui_state(job_request, env_with_lang)
            check_urls = set(vcfg["comfyui_urls"]) | set(saved_resume_urls)

            def _can_probe_comfy():
                stopping = runtime.stopping_urls(runtime_env)
                if stopping and (stopping & check_urls):
                    if allow_partial_drain:
                        return False
                    raise InputError("comfy_runtime_action", detail=colab_runtime.message("colab_busy"))
                return True

            if not _can_probe_comfy():
                return
            probe_urls = list(vcfg["comfyui_urls"])
            if vcfg_invalid:
                if needs_pool_url:
                    probe_urls = list(dict.fromkeys([*saved_resume_urls, *vcfg["comfyui_urls"]]))
                elif saved_resume_urls:
                    has_relocatable = any(film._is_trycloudflare_url(u) for u in saved_resume_urls)
                    reloc_candidates = [u for u in vcfg["comfyui_urls"] if film._is_trycloudflare_url(u)] if has_relocatable else []
                    probe_urls = list(dict.fromkeys([*saved_resume_urls, *reloc_candidates]))
                else:
                    probe_urls = []
                if not probe_urls:
                    if allow_partial_drain:
                        return
                    raise InputError("comfy_offline")
                probe_env = config.drain_video_env(env_with_lang, comfyui_urls=probe_urls)
            elif not needs_pool_url and saved_resume_urls:
                has_relocatable = any(film._is_trycloudflare_url(u) for u in saved_resume_urls)
                reloc_candidates = [u for u in vcfg["comfyui_urls"] if film._is_trycloudflare_url(u)] if has_relocatable else []
                probe_urls = list(dict.fromkeys([*saved_resume_urls, *reloc_candidates]))
                probe_env = {**env_with_lang, "COMFYUI_URL": config.format_endpoint_urls(probe_urls)}
            elif job_request.get("drain_only") and saved_resume_urls:
                probe_urls = list(dict.fromkeys([*saved_resume_urls, *vcfg["comfyui_urls"]]))
                probe_env = {**env_with_lang, "COMFYUI_URL": config.format_endpoint_urls(probe_urls)}
            else:
                probe_env = env_with_lang
            if allow_partial_drain and video_provider_missing_keys("comfyui", probe_env):
                return
            probe = colab_runtime.probe_comfyui(probe_env)
            if probe["online"]:
                if not _can_probe_comfy():
                    return
                runtime.mark_local_activity()
                ensure_keepalive_monitor()
                runtime.trigger_keepalive_async(runtime_env, force_busy=True)
                return
            if allow_partial_drain:
                return
            if probe.get("auth_failed"):
                raise InputError("comfy_auth_failed", code=probe.get("status_code", 401))
            primary_url = "" if job_request.get("drain_only") else runtime._primary_url(vcfg)
            can_auto_start_primary = (not job_request.get("drain_only")) and (
                needs_pool_url or (bool(primary_url) and primary_url in probe_urls)
            )
            if can_auto_start_primary and vcfg["colab_auto_start"] and colab_runtime.find_colab_bin(env_with_lang):
                try:
                    start_st = runtime.start_async(env_with_lang)
                    ensure_keepalive_monitor()
                except (colab_runtime.RuntimeBusyError, colab_runtime.RuntimeUnavailableError, ValueError) as exc:
                    raise InputError("comfy_runtime_action", detail=str(exc)) from exc
                if isinstance(start_st, dict) and start_st.get("state") == "online":
                    raise InputError("comfy_offline")
                raise InputError("comfy_starting")
            raise InputError("comfy_offline")

    jobs.before_video_launch = ensure_video_runtime
    jobs.env_provider = current_runtime_env

    verified_images = set()

    def send_verified_image(path):
        resolved = path.resolve()
        try:
            st = resolved.stat()
        except FileNotFoundError:
            raise InputError("not_found", value=path.name)
        token = f"{st.st_mtime_ns}:{st.st_size}"
        stamp = (str(resolved), st.st_mtime_ns, st.st_size)
        if stamp not in verified_images:
            verify_image(resolved)
            if len(verified_images) >= 512:
                verified_images.clear()
            verified_images.add(stamp)
        if request.if_none_match and request.if_none_match.contains(token):
            response = app.response_class(status=304)
            response.set_etag(token)
            return response
        response = send_file(resolved, conditional=False)
        response.set_etag(token)
        response.last_modified = st.st_mtime
        response.make_conditional(request.environ)
        return response

    def language():
        return "en" if request.headers.get("Accept-Language", "").lower().startswith("en") else "zh-CN"

    def redact_runtime_payload(payload):
        if not isinstance(payload, dict):
            return payload
        cleaned = dict(payload)
        if isinstance(cleaned.get("error"), str):
            cleaned["error"] = jobs.redact(cleaned["error"])
        if isinstance(cleaned.get("keyring_warning"), str):
            cleaned["keyring_warning"] = jobs.redact(cleaned["keyring_warning"])
        if isinstance(cleaned.get("logs"), list):
            cleaned["logs"] = [jobs.redact(str(line)) for line in cleaned["logs"]]
        if isinstance(cleaned.get("cli_auth"), dict):
            cleaned["cli_auth"] = redact_runtime_payload(cleaned["cli_auth"])
        if isinstance(cleaned.get("status"), dict):
            cleaned["status"] = redact_runtime_payload(cleaned["status"])
        if isinstance(cleaned.get("managed_nodes"), list):
            cleaned["managed_nodes"] = [redact_runtime_payload(item) for item in cleaned["managed_nodes"]]
        return cleaned

    def settings():
        vcfg = config.video_settings(env)
        return {"keys": {key: bool(env.get(key, "").strip()) for key in KEYS},
                "VIDEO_PROVIDER": vcfg["provider"],
                "COMFYUI_URL": vcfg["comfyui_urls_text"],
                "COMFYUI_URLS": vcfg["comfyui_urls"],
                "COMFYUI_CONCURRENCY": str(vcfg["comfyui_concurrency"]) if vcfg["comfyui_concurrency_explicit"] else "",
                "effective_comfyui_concurrency": vcfg["comfyui_concurrency"],
                "COMFYUI_PRESET": vcfg["comfyui_preset"],
                "COMFYUI_RESOLUTION": vcfg["comfyui_resolution"],
                "COMFYUI_UPSCALE": "1" if vcfg["comfyui_upscale"] else "0",
                "COLAB_GPU": vcfg["colab_gpu"],
                "COLAB_AUTO_START": "1" if vcfg["colab_auto_start"] else "0",
                "comfy_requires_key": vcfg["comfy_requires_key"],
                "LLM_BASE_URL": env["LLM_BASE_URL"],
                "LLM_MODEL": env["LLM_MODEL"], "LLM_PROVIDER": config.llm_settings(env)["provider"],
                "llm_providers": {provider: {**config.llm_settings({**env, "LLM_PROVIDER": provider}),
                                             "key_names": list(config.llm_settings({**env, "LLM_PROVIDER": provider})["key_names"])}
                                  for provider in config.LLM_DEFAULTS},
                "rewriter": "llm", "python": platform.python_version(),
                "ffmpeg": bool(shutil.which("ffmpeg")), "ffprobe": bool(shutil.which("ffprobe")), "saved_to_env": env_path.is_file(),
                "output_root": str(saved_output_root(root, storage))}

    @app.before_request
    def local_requests():
        # A custom header forces a cross-origin preflight, for which we grant no CORS access.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if request.headers.get("X-Workbench") != "1" or (origin and origin != request.host_url.rstrip("/")):
                raise InputError("origin")
            if request.method == "POST" and request.is_json and request.get_data():
                try:
                    request.get_json()
                except BadRequest:
                    # Preserve each route's existing handling of other parse failures.
                    pass
            if (
                request.path.startswith("/api/jobs")
                or request.path in ("/api/runtime/start", "/api/runtime/drive-ack")
                or request.path.startswith("/api/runtime/cli-auth/")
            ):
                runtime.mark_local_activity()

    @app.after_request
    def headers(response):
        if "ETag" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        else:
            response.headers.setdefault("Cache-Control", "private, no-cache")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; style-src 'self'; style-src-attr 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    def _redact_recursive(value):
        if isinstance(value, str):
            return jobs.redact(value)
        if isinstance(value, dict):
            return {k: _redact_recursive(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_redact_recursive(v) for v in value]
        if isinstance(value, tuple):
            return [_redact_recursive(v) for v in value]
        return value

    def _is_job_problem_request():
        if request.endpoint in JOB_PROBLEM_ENDPOINTS:
            return True
        if request.endpoint is None:
            return bool(_JOB_PROBLEM_PATH_RE.fullmatch(request.path))
        return False

    def _write_correlation_trace(instance, endpoint_name, exc, identifier=None, number=None):
        endpoint_name = "".join(char for char in str(endpoint_name)[:256] if char.isprintable())
        trace = "; ".join(
            f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
            for frame in traceback.extract_tb(exc.__traceback__)[-5:]
        ) if getattr(exc, "__traceback__", None) is not None else ""
        if isinstance(identifier, str) and identifier in jobs.records:
            extra = f" segment={number}" if number is not None else f" endpoint={endpoint_name}"
            jobs.append_job_log(
                identifier,
                f"correlation={instance}{extra} error={type(exc).__name__} trace={trace}\n",
            )
            return
        try:
            with control._safe_child_location(storage, "server.log") as (child, dfd):
                flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                fd = os.open(child, flags, 0o600, dir_fd=dfd)
                with os.fdopen(fd, "a", encoding="utf-8") as log:
                    opened = os.fstat(log.fileno())
                    current = os.lstat(child, dir_fd=dfd)
                    if (not stat.S_ISREG(opened.st_mode) or not stat.S_ISREG(current.st_mode)
                            or not os.path.samestat(opened, current)
                            or (dfd is None and control._has_symlink_ancestor(Path(child)))):
                        raise OSError("Unsafe server.log")
                    log.write(f"correlation={instance} endpoint={endpoint_name} error={type(exc).__name__} trace={trace}\n")
        except OSError:
            app.logger.error("Cannot write trace %s", instance)

    def api_problem(code, detail, status, *, title_key, doc_anchor, field=None, instance=None, **extensions):
        detail = jobs.redact(str(detail))
        safe_ext = {k: _redact_recursive(v) for k, v in extensions.items()}
        body = dict(type="urn:workbench:error:" + code, title=message(title_key, language()), status=status,
                    detail=detail, error=detail, code=code, doc_anchor=doc_anchor, **safe_ext)
        if field:
            body['field'] = field
        if instance:
            body['instance'] = instance
        response = jsonify(body)
        response.status_code = status
        response.mimetype = 'application/problem+json'
        return response

    def segment_problem(code, detail, status, **extensions):
        return api_problem(code, detail, status, title_key="segment_problem_title",
                           doc_anchor="docs/workbench.md#video-prompt-errors", **extensions)

    def film_problem(code, detail, status, *, fix=None, **extensions):
        return api_problem(code, detail, status, title_key="dialogue_problem_title",
                           doc_anchor="docs/workbench.md#dialogue-preflight", fix=jobs.redact(fix or detail), **extensions)

    def job_problem(code, detail, status, *, fix=None, recovery=None, context=None, field=None, instance=None, **extensions):
        extra = dict(extensions)
        if fix is not None:
            extra["fix"] = fix
        if recovery is not None:
            extra["recovery"] = recovery
        if context is not None:
            extra["context"] = context
        return api_problem(
            code,
            detail,
            status,
            title_key="job_control_problem_title",
            doc_anchor="docs/workbench.md#job-control-errors",
            field=field,
            instance=instance,
            **extra,
        )

    def _optional_json_object():
        raw = request.get_data()
        if not raw:
            return {}, None
        if not request.is_json:
            lang = language()
            return None, job_problem(
                "request_content_type_invalid",
                message("request_content_type_invalid", lang),
                415,
                field="request",
                fix=message("request_content_type_invalid", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        try:
            value = raw.decode("utf-8")
            _check_json_depth(value)
            parsed = json.loads(value)
            _check_json_strings(parsed)
        except (UnicodeDecodeError, ValueError, RecursionError):
            lang = language()
            return None, job_problem(
                "request_json_invalid",
                message("request_json_invalid", lang),
                400,
                field="request",
                fix=message("request_json_invalid", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        if not isinstance(parsed, dict):
            lang = language()
            return None, job_problem(
                "request_json_invalid",
                message("request_json_invalid", lang),
                400,
                field="request",
                fix=message("request_json_invalid", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        return parsed, None

    @app.errorhandler(OperationMismatchError)
    def operation_mismatch_error(exc):
        lang = language()
        identifier = (request.view_args or {}).get("identifier", "<id>")
        return job_problem(
            "job_operation_mismatch",
            exc.localized(lang),
            409,
            fix=message("job_operation_mismatch_fix", lang),
            recovery={"action": "reconcile", "side_effects": "none", "reconcile": f"GET /api/jobs/{identifier}"},
            context={
                "expected_operation_id": exc.expected_operation_id,
                "current_operation_id": exc.current_operation_id,
                "current_status": exc.current_status,
            },
        )

    @app.errorhandler(DeleteBlockedError)
    def delete_blocked_error(exc):
        lang = language()
        return job_problem(
            "job_delete_unsettled_tasks",
            exc.localized(lang),
            400,
            fix=message("job_delete_unsettled_fix", lang),
            recovery={"action": "do_first", "side_effects": "none", "reconcile": f"GET /api/jobs/{exc.job_id}"},
            context={
                "job_id": exc.job_id,
                "status": exc.status,
                "state_unreadable": exc.state_unreadable,
                "blocking_items": exc.blocking_items,
            },
        )

    @app.errorhandler(DeleteIOError)
    def delete_io_error(exc):
        lang = language()
        instance = uuid.uuid4().hex
        _write_correlation_trace(instance, request.endpoint or "delete_job", exc)
        return job_problem(
            "job_delete_io_error",
            message("job_delete_io_error", lang, path=exc.path, detail=exc.detail),
            500,
            instance=instance,
            fix=message("job_control_retry_fix", lang),
            recovery={"action": "retry", "side_effects": exc.side_effects},
            context={"path": exc.path},
        )

    @app.errorhandler(ControlWriteError)
    def control_write_error(exc):
        lang = language()
        instance = uuid.uuid4().hex
        identifier = (request.view_args or {}).get("identifier")
        _write_correlation_trace(instance, request.endpoint or "control", exc, identifier=identifier)
        return job_problem(
            "job_control_write_failed",
            message("job_control_write_failed", lang, detail=str(exc)),
            500,
            instance=instance,
            fix=message("job_control_retry_fix", lang),
            recovery={"action": "retry", "side_effects": "none"},
        )

    @app.errorhandler(JobControlStateError)
    def job_control_state_error(exc):
        lang = language()
        return job_problem(
            exc.key,
            exc.localized(lang),
            400,
            fix=message("job_not_active_fix", lang),
            recovery={"action": "reconcile", "side_effects": "none"},
        )

    @app.errorhandler(JobLogUnsafeError)
    def job_log_unsafe_error(exc):
        lang = language()
        return job_problem(
            "job_log_unsafe",
            exc.localized(lang),
            400,
            fix=message("job_control_retry_fix", lang),
            recovery={"action": "ask_human", "side_effects": "none"},
        )

    @app.errorhandler(InputError)
    def input_error(exc):
        lang = language()
        status = 404 if exc.key in ("not_found", "job_output_dir_missing", "job_prefill_missing") else 400
        if request.endpoint in ('regenerate_segment', 'rewrite_segment', 'rewrite_prompts'):
            field = exc.values.get('field') or {'segment_changed': 'version', 'segment_number': 'number'}.get(exc.key)
            return segment_problem(exc.key, exc.localized(lang), status, field=field)
        if request.endpoint == "film_references":
            return film_problem(exc.key, exc.localized(lang), status, field=exc.values.get("field"))
        if _is_job_problem_request():
            fix = message("job_origin_fix", lang) if exc.key == "origin" else (
                message("job_prefill_fix", lang) if exc.key in ("job_prefill_missing", "job_prefill_corrupt") else exc.localized(lang)
            )
            return job_problem(
                exc.key,
                exc.localized(lang),
                status,
                field=exc.values.get("field"),
                fix=fix,
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        return jsonify(error=jobs.redact(exc.localized(lang))), status

    @app.errorhandler(HTTPException)
    def http_error(exc):
        lang = language()
        if request.endpoint == "film_references" and exc.code in (400, 413, 415):
            code = {400: "dialogue_request_json", 413: "dialogue_request_size", 415: "dialogue_request_type"}[exc.code]
            return film_problem(code, message(code, lang), exc.code, field="request")
        if _is_job_problem_request():
            fix = message("http_method_fix", lang) if exc.code == 405 else message("request_json_invalid", lang)
            return job_problem(
                f"http_{exc.code}",
                message("http", lang, code=exc.code, detail=exc.description),
                exc.code,
                fix=fix,
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        return jsonify(error=message("http", lang, code=exc.code, detail=exc.description)), exc.code

    @app.errorhandler(JSONNestingError)
    def json_nesting_error(exc):
        if request.endpoint == "film_references":
            code = "dialogue_request_json"
            return film_problem(code, message(code, language()), 400, field="request")
        detail = message("request_json_invalid", language())
        return job_problem("request_json_invalid", detail, 400, field="request",
                           fix=detail, recovery={"action": "fix_input", "side_effects": "none"})

    @app.errorhandler(Exception)
    def unexpected_error(exc):
        lang = language()
        if request.endpoint == "film_references":
            instance = uuid.uuid4().hex
            _write_correlation_trace(instance, "film_references", exc)
            code = "dialogue_internal"
            return film_problem(code, message(code, lang, instance=instance), 500,
                                instance=instance, recovery={"side_effects": "none"},
                                context={"endpoint": "/api/film/references"})
        if request.endpoint in ('regenerate_segment', 'rewrite_segment', 'rewrite_prompts', 'get_job'):
            instance = uuid.uuid4().hex
            number = (request.view_args or {}).get('number', '?')
            identifier = (request.view_args or {}).get('identifier', '?')
            _write_correlation_trace(instance, request.endpoint, exc, identifier=identifier, number=number)
            return segment_problem('segment_internal', message('segment_internal', lang, number=number, instance=instance), 500, instance=instance)
        if _is_job_problem_request():
            instance = uuid.uuid4().hex
            identifier = (request.view_args or {}).get("identifier")
            _write_correlation_trace(instance, request.endpoint or request.path, exc, identifier=identifier)
            return job_problem(
                "job_control_internal",
                message("job_control_internal", lang, instance=instance),
                500,
                instance=instance,
                fix=message("job_control_retry_fix", lang),
                recovery={"action": "ask_human", "side_effects": "unknown", "max_retries": 0},
            )
        return jsonify(error=message("internal", lang, detail=jobs.redact(f"{type(exc).__name__}: {exc}"))), 500

    @app.get("/")
    def index():
        return render_template("index.html", subtitle_checks_enabled=config.SUBTITLE_CHECKS_ENABLED)

    @app.get("/jobs/<identifier>")
    def result_page(identifier):
        return render_template("results.html", job_id=identifier)

    @app.get("/api/bootstrap")
    def bootstrap():
        return jsonify(config=settings(), jobs=jobs.summaries())

    @app.get("/api/film/example")
    def download_film_example():
        source = json.loads((root / "examples" / "film.example.json").read_text(encoding="utf-8"))
        example = describe_references(source)["film"]
        return app.response_class(json.dumps(example, ensure_ascii=False, indent=2) + "\n", mimetype="application/json",
                                  headers={"Content-Disposition": 'attachment; filename="film.example.json"'})

    @app.post("/api/config")
    def configure():
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("config", values, "object")
        persist = values.pop("persist", True)
        if not isinstance(persist, bool):
            invalid("persist", persist, "choice")
        updates = {}
        for key, value in values.items():
            if key not in FIELDS:
                invalid("config", key, "choice")
            # Never quote a key's value in an error response.
            if not isinstance(value, str) or "\0" in value or (key != "COMFYUI_URL" and len(f"{key}={value}".splitlines()) != 1):
                invalid(key, "[REDACTED]" if key in KEYS else value, "text")
            if key in KEYS and not value.strip():
                continue
            if key == "LLM_PROVIDER" and value.strip() not in config.LLM_DEFAULTS:
                invalid(key, value, "choice")
            if key == "VIDEO_PROVIDER":
                value = value.strip().lower()
                if value not in config.VIDEO_PROVIDERS:
                    invalid(key, value, "choice")
            if key == "COMFYUI_PRESET":
                value = value.strip().lower()
                if value not in config.COMFY_PRESETS:
                    invalid(key, value, "choice")
            if key == "COMFYUI_RESOLUTION":
                value = value.strip().lower()
                if value not in config.COMFY_RESOLUTIONS:
                    invalid(key, value, "choice")
            if key == "COLAB_GPU":
                value = value.strip().upper()
                if value not in config.COLAB_GPUS:
                    invalid(key, value, "choice")
            if key in ("COMFYUI_UPSCALE", "COLAB_AUTO_START"):
                raw_flag = value.strip().lower()
                if raw_flag not in ("0", "1", "true", "false", "yes", "no", "on", "off"):
                    invalid(key, value, "choice")
                value = "1" if raw_flag in ("1", "true", "yes", "on") else "0"
            if key == "COMFYUI_CONCURRENCY":
                cleaned_conc = value.strip()
                if not cleaned_conc:
                    updates[key] = None
                    continue
                try:
                    parsed_conc = config._parse_positive_int(cleaned_conc, key)
                except ValueError:
                    invalid(key, cleaned_conc, "number", low=1, high=64)
                if parsed_conc > 64:
                    invalid(key, cleaned_conc, "number", low=1, high=64)
                updates[key] = str(parsed_conc)
                continue
            if key == "LLM_BASE_URL":
                try:
                    cleaned_url = config.validate_endpoint_url(value, key)
                except ValueError:
                    invalid(key, "[URL]", "choice")
                value = cleaned_url
            if key == "COMFYUI_URL":
                if not value.strip():
                    updates[key] = ""
                    continue
                try:
                    parsed_urls = config.parse_endpoint_urls(value, key)
                except ValueError:
                    invalid(key, "[URL]", "choice")
                updates[key] = config.format_endpoint_urls(parsed_urls)
                continue
            updates[key] = text(value, key, empty=key in KEYS)
        saved_nodes = {slot_n: runtime.remembered_node(slot_n) for slot_n in colab_runtime.MANAGED_SLOTS}
        with jobs.lock:
            disk_updates = dict(updates)
            mem_updates = dict(updates)
            if "LLM_BASE_URL" in updates and "LLM_API_KEY" not in updates:
                new_origin = config.url_origin(updates["LLM_BASE_URL"])
                mem_changed = new_origin != config.url_origin(env.get("LLM_BASE_URL", ""))
                if mem_changed:
                    mem_updates["LLM_API_KEY"] = None
                if persist:
                    disk_file = config.read_env_file(env_path)
                    disk_base = disk_file.get("LLM_BASE_URL") or config.LLM_DEFAULTS["apimart"]["base_url"]
                    disk_changed = new_origin != config.url_origin(disk_base)
                    if disk_changed or mem_changed or (not env.get("LLM_API_KEY", "").strip() and "LLM_API_KEY" in disk_file):
                        disk_updates["LLM_API_KEY"] = None
            if "COMFYUI_URL" in updates and "COMFYUI_API_KEY" not in updates:
                def _comfy_origins(raw_str: str) -> set[tuple[str, str, int | None]]:
                    try:
                        return {config.url_origin(u) for u in config.parse_endpoint_urls(raw_str or "", "COMFYUI_URL")}
                    except ValueError:
                        return set()
                new_comfy_origins = _comfy_origins(updates["COMFYUI_URL"])
                mem_comfy_origins = _comfy_origins(env.get("COMFYUI_URL", ""))
                comfy_mem_changed = bool(mem_comfy_origins) and not (new_comfy_origins & mem_comfy_origins)
                if comfy_mem_changed:
                    mem_updates["COMFYUI_API_KEY"] = None
                if persist:
                    disk_file = config.read_env_file(env_path)
                    disk_comfy_origins = _comfy_origins(disk_file.get("COMFYUI_URL") or "")
                    comfy_disk_changed = bool(disk_comfy_origins) and not (new_comfy_origins & disk_comfy_origins)
                    if comfy_disk_changed or comfy_mem_changed or (not env.get("COMFYUI_API_KEY", "").strip() and "COMFYUI_API_KEY" in disk_file):
                        disk_updates["COMFYUI_API_KEY"] = None
            old_comfy_key = env.get("COMFYUI_API_KEY", "")
            new_comfy_key = (
                "" if mem_updates["COMFYUI_API_KEY"] is None else mem_updates["COMFYUI_API_KEY"]
            ) if "COMFYUI_API_KEY" in mem_updates else old_comfy_key
            slot_urls = {
                slot_n: str((node or {}).get("url") or "").strip().rstrip("/")
                for slot_n, node in saved_nodes.items()
            }
            disk_key_mismatches: dict[str, bool] = {}
            for slot_n, saved_node in saved_nodes.items():
                slot_url = slot_urls[slot_n]
                mem_key_mismatch = bool(saved_node) and not colab_runtime.ColabRuntimeManager._node_key_matches(saved_node, new_comfy_key)
                disk_key_mismatch = False
                if slot_url and mem_key_mismatch:
                    try:
                        base_mem_urls = config.parse_endpoint_urls(
                            mem_updates.get("COMFYUI_URL", env.get("COMFYUI_URL", "")) or "", "COMFYUI_URL"
                        )
                    except ValueError:
                        base_mem_urls = []
                    if slot_url in base_mem_urls:
                        stripped_mem = colab_runtime.merge_ephemeral_url(base_mem_urls, slot_url, None)
                        mem_updates["COMFYUI_URL"] = config.format_endpoint_urls(stripped_mem)
                if slot_url and persist and "COMFYUI_API_KEY" in disk_updates:
                    effective_disk_key = "" if disk_updates["COMFYUI_API_KEY"] is None else disk_updates["COMFYUI_API_KEY"]
                    disk_key_mismatch = not colab_runtime.ColabRuntimeManager._node_key_matches(saved_node, effective_disk_key)
                    if disk_key_mismatch:
                        disk_env = config.read_env_file(env_path) if env_path.is_file() else {}
                        disk_src = (
                            disk_updates["COMFYUI_URL"]
                            if "COMFYUI_URL" in disk_updates
                            else disk_env.get("COMFYUI_URL", "")
                        )
                        try:
                            base_disk_urls = config.parse_endpoint_urls(disk_src or "", "COMFYUI_URL")
                        except ValueError:
                            base_disk_urls = []
                        if slot_url in base_disk_urls:
                            stripped_disk = colab_runtime.merge_ephemeral_url(base_disk_urls, slot_url, None)
                            disk_updates["COMFYUI_URL"] = config.format_endpoint_urls(stripped_disk)
                disk_key_mismatches[slot_n] = disk_key_mismatch
            if persist:
                save_env(env_path, disk_updates)
            for k, v in mem_updates.items():
                env[k] = "" if v is None else v
            jobs.remember_secrets(env)
            updated_disk_comfy_urls = (
                config.parse_endpoint_urls(disk_updates.get("COMFYUI_URL") or "", "COMFYUI_URL")
                if persist and "COMFYUI_URL" in disk_updates
                else None
            )
        for slot_n in colab_runtime.MANAGED_SLOTS:
            slot_url = slot_urls[slot_n]
            if slot_url and persist and (
                disk_key_mismatches.get(slot_n)
                or (updated_disk_comfy_urls is not None and slot_url not in updated_disk_comfy_urls)
            ):
                runtime.forget_remembered_node(slot_n, expected_url=slot_url)
        return jsonify(settings())

    def _parse_runtime_slot(values):
        raw_slot = values.get("slot") if isinstance(values, dict) else None
        if raw_slot is None:
            return "primary"
        if not isinstance(raw_slot, str):
            invalid("slot", raw_slot, "choice")
        try:
            return colab_runtime.normalize_slot(raw_slot)
        except ValueError:
            invalid("slot", raw_slot, "choice")

    @app.get("/api/runtime/status")
    def runtime_status():
        lang = language()
        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
        with use_lang(lang):
            st = runtime.status(current_env)
            if st.get("state") == "online" or any(
                isinstance(m, dict) and m.get("state") in ("online", "provisioning", "awaiting_drive_auth", "starting_comfy")
                for m in (st.get("managed_nodes") or [])
            ):
                ensure_keepalive_monitor()
            with jobs.lock:
                vcfg = config.video_settings(env)
                st["effective_comfyui_concurrency"] = vcfg["comfyui_concurrency"]
            return jsonify(redact_runtime_payload(st))

    @app.post("/api/runtime/start")
    def runtime_start():
        values = request.get_json(silent=True)
        if values is None:
            values = {}
        if not isinstance(values, dict):
            invalid("runtime", values, "object")
        slot = _parse_runtime_slot(values)
        lang = language()
        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
        with use_lang(lang):
            try:
                st = runtime.start_async(current_env) if slot == "primary" else runtime.start_async(current_env, slot=slot)
            except (ValueError, colab_runtime.RuntimeBusyError, colab_runtime.RuntimeUnavailableError) as exc:
                raise InputError("comfy_runtime_action", detail=str(exc)) from exc
            ensure_keepalive_monitor()
            return jsonify(redact_runtime_payload(st))

    @app.post("/api/runtime/drive-ack")
    def runtime_drive_ack():
        values = request.get_json(silent=True)
        if values is None:
            values = {}
        if not isinstance(values, dict):
            invalid("runtime", values, "object")
        slot = _parse_runtime_slot(values) if "slot" in values and values.get("slot") is not None else None
        lang = language()
        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
        with use_lang(lang):
            ack = runtime.submit_drive_authorized() if slot is None else runtime.submit_drive_authorized(slot=slot)
            ack["status"] = runtime.status(current_env)
            return jsonify(redact_runtime_payload(ack))

    @app.post("/api/runtime/cli-auth/start")
    def runtime_cli_auth_start():
        values = request.get_json(silent=True)
        if values is None:
            values = {}
        if not isinstance(values, dict):
            invalid("runtime", values, "object")
        restart = values.get("restart", False)
        if not isinstance(restart, bool):
            invalid("restart", restart, "choice")
        lang = language()
        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
        with use_lang(lang):
            try:
                res = runtime.start_cli_auth(current_env, restart=restart)
            except (ValueError, colab_runtime.RuntimeBusyError, colab_runtime.RuntimeUnavailableError, RuntimeError) as exc:
                raise InputError("comfy_runtime_action", detail=str(exc)) from exc
            return jsonify(redact_runtime_payload(res))

    @app.post("/api/runtime/cli-auth/submit")
    def runtime_cli_auth_submit():
        values = request.get_json(silent=True)
        if not isinstance(values, dict):
            invalid("runtime", "[REDACTED]", "object")
        raw_code = values.get("code")
        if not isinstance(raw_code, str):
            invalid("code", "[REDACTED]", "text")
        raw_auth_id = values.get("auth_id")
        if raw_auth_id is not None and not isinstance(raw_auth_id, str):
            invalid("auth_id", raw_auth_id, "text")
        auth_id = raw_auth_id.strip() if isinstance(raw_auth_id, str) and raw_auth_id.strip() else None
        lang = language()
        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
        with use_lang(lang):
            try:
                res = runtime.submit_cli_auth_code(raw_code, current_env, auth_id=auth_id)
            except (ValueError, colab_runtime.RuntimeBusyError, colab_runtime.RuntimeUnavailableError) as exc:
                raise InputError("comfy_runtime_action", detail=str(exc)) from exc
            return jsonify(redact_runtime_payload(res))

    @app.post("/api/runtime/cli-auth/cancel")
    def runtime_cli_auth_cancel():
        values = request.get_json(silent=True)
        if values is None:
            values = {}
        if not isinstance(values, dict):
            invalid("runtime", values, "object")
        raw_auth_id = values.get("auth_id")
        if raw_auth_id is not None and not isinstance(raw_auth_id, str):
            invalid("auth_id", raw_auth_id, "text")
        auth_id = raw_auth_id.strip() if isinstance(raw_auth_id, str) and raw_auth_id.strip() else None
        lang = language()
        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
        with use_lang(lang):
            res = runtime.cancel_cli_auth(current_env, auth_id=auth_id)
            return jsonify(redact_runtime_payload(res))

    @app.post("/api/runtime/stop")
    def runtime_stop():
        values = request.get_json(silent=True)
        if values is None:
            values = {}
        if not isinstance(values, dict):
            invalid("runtime", values, "object")
        force = values.get("force", False)
        if not isinstance(force, bool):
            invalid("force", force, "choice")
        slot = _parse_runtime_slot(values)
        lang = language()
        def local_video_busy() -> bool:
            with jobs.lock:
                return jobs.has_active_video_work() or jobs.is_probing_launch()

        with jobs.lock:
            current_env = {**env, "H3_LANG": lang}
            local_busy = jobs.has_active_video_work() or jobs.is_probing_launch()
        with use_lang(lang):
            try:
                if slot == "primary":
                    res = runtime.stop(
                        environ=current_env,
                        force=force,
                        local_busy=local_busy,
                        local_busy_provider=local_video_busy,
                    )
                else:
                    res = runtime.stop(
                        environ=current_env,
                        force=force,
                        local_busy=local_busy,
                        local_busy_provider=local_video_busy,
                        slot=slot,
                    )
            except (colab_runtime.RuntimeBusyError, colab_runtime.RuntimeUnavailableError, RuntimeError) as exc:
                raise InputError("comfy_runtime_action", detail=str(exc)) from exc
            return jsonify(redact_runtime_payload(res))

    @app.post("/api/output-folder/pick")
    def pick_output_folder():
        if not folder_picker_lock.acquire(blocking=False):
            raise InputError("output_picker_busy")
        try:
            selected = choose_output_folder(saved_output_root(root, storage), language())
            if selected is None:
                return jsonify(cancelled=True, output_root=str(saved_output_root(root, storage)))
            with jobs.lock:
                folder = save_output_root(selected, root, storage)
            return jsonify(cancelled=False, output_root=str(folder))
        finally:
            folder_picker_lock.release()

    @app.post("/api/uploads")
    def upload():
        images = request.files.getlist("images")
        if not 1 <= len(images) <= 9:
            raise InputError("upload")
        folder = storage / "uploads"
        folder.mkdir(exist_ok=True)
        saved, result = [], []
        try:
            for uploaded in images:
                suffix = Path(uploaded.filename or "").suffix.lower()
                if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
                    raise InputError("image", path=uploaded.filename)
                path = folder / (uuid.uuid4().hex + suffix)
                saved.append(path)
                uploaded.save(path)
                verify_image(path)
                result.append({"id": path.name, "name": uploaded.filename, "path": str(path), "url": f"/api/uploads/{path.name}"})
        except Exception:
            for path in saved:
                path.unlink(missing_ok=True)
            raise
        return jsonify(files=result)

    @app.get("/api/uploads/<name>")
    def uploaded_image(name):
        folder = storage / "uploads"
        path = (folder / name).resolve()
        if not path.is_relative_to(folder) or not path.is_file() or path.suffix not in (".png", ".jpg", ".jpeg", ".webp"):
            raise InputError("not_found", value=name)
        return send_file(path)

    @app.post("/api/jobs")
    def create_job():
        payload = request.get_json()
        lang = language()
        with jobs.lock:
            if isinstance(payload, dict) and not payload.get("output_dir"):
                payload = {**payload, "output_root": payload.get("output_root") or str(saved_output_root(root, storage))}
            if isinstance(payload, dict) and payload.get("kind") == "film" and "reference_bindings" in payload:
                payload = bind_references(payload, storage / "uploads", lang)
            env_snapshot = dict(env)
        return jsonify(jobs.create(payload, env_snapshot, lang)), 201

    @app.post("/api/film/references")
    def film_references():
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise InputError("dialogue_request_json", field="request")
        with jobs.lock:
            env_snapshot = dict(env)
        return jsonify(describe_references(payload.get("film"), lang=language(),
                                           include_preflight=True, environ=env_snapshot))

    @app.get("/api/jobs/<identifier>")
    def get_job(identifier):
        raw_inc = request.args.get("include_logs", "1").strip().lower()
        include_logs = raw_inc not in ("0", "false")
        jobs.invalidate_summary_cache(identifier)
        return jsonify(jobs.snapshot(identifier, include_logs=include_logs))

    @app.post("/api/jobs/<identifier>/pause")
    def pause_job(identifier):
        body, err = _optional_json_object()
        if err is not None:
            return err
        op_id = body.get("operation_id")
        if op_id is not None:
            op_id = text(op_id, "operation_id")
        return jsonify(jobs.pause(identifier, operation_id=op_id))

    @app.post("/api/jobs/<identifier>/stop")
    def stop_job(identifier):
        body, err = _optional_json_object()
        if err is not None:
            return err
        op_id = body.get("operation_id")
        if op_id is not None:
            op_id = text(op_id, "operation_id")
        raw_wait = body.get("wait_seconds", 1.5)
        if raw_wait is None:
            wait_seconds = 1.5
        else:
            if (
                isinstance(raw_wait, bool)
                or not isinstance(raw_wait, (int, float))
                or (isinstance(raw_wait, float) and not math.isfinite(raw_wait))
                or not (0 <= raw_wait <= 15)
            ):
                invalid("wait_seconds", raw_wait, "number", low=0, high=15)
            wait_seconds = float(raw_wait)
        status_code, payload = jobs.stop(identifier, operation_id=op_id, wait_seconds=wait_seconds)
        if status_code == 500:
            lang = language()
            instance = uuid.uuid4().hex
            with jobs.lock:
                rec = jobs.records.get(identifier) or {}
                out_dir = rec.get("output_dir") or ""
                pid = rec.get("pid")
            jobs.append_job_log(
                identifier,
                f"correlation={instance} endpoint=stop_job error=CleanupFailed detail={payload.get('error') or ''}\n",
            )
            return job_problem(
                "job_stop_cleanup_failed",
                payload.get("error") or message("job_stop_cleanup_failed", lang, pid=pid or identifier, detail="cleanup failed"),
                500,
                instance=instance,
                fix=message("job_stop_cleanup_failed_fix", lang),
                recovery={"action": "ask_human", "side_effects": "unknown", "remote_cancelled": False, "max_retries": 0},
                context={
                    "job_id": identifier,
                    "operation_id": payload.get("operation_id"),
                    "pid": pid,
                    "lock_path": str(Path(out_dir) / "inputs" / "worker.lock") if out_dir else None,
                },
                job=payload,
            )
        return jsonify(payload), status_code

    @app.delete("/api/jobs/<identifier>")
    def delete_job(identifier):
        body, err = _optional_json_object()
        if err is not None:
            return err
        force = request.args.get("force") == "1"
        ack_raw = body.get("acknowledge_unsettled", False)
        if "acknowledge_unsettled" in body and not isinstance(ack_raw, bool):
            invalid("acknowledge_unsettled", ack_raw, "choice")
        return jsonify(jobs.delete(identifier, force=force, acknowledge_unsettled=(ack_raw is True)))

    @app.post("/api/jobs/<identifier>/open-folder")
    def open_job_folder(identifier):
        lang = language()
        body, err = _optional_json_object()
        if err is not None:
            return err
        if "path" in body:
            return job_problem(
                "open_folder_client_path_forbidden",
                message("open_folder_client_path_forbidden", lang),
                400,
                field="path",
                fix=message("open_folder_client_path_fix", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        with jobs.lock:
            record = dict(jobs.find(identifier))
        raw_str = str(record.get("output_dir") or "").strip()
        if not raw_str:
            return job_problem(
                "job_output_dir_missing",
                message("job_output_dir_missing", lang, path=""),
                404,
                fix=message("open_folder_manual_fix", lang, path=""),
                context={"path": ""},
                recovery={"action": "reconcile", "side_effects": "none"},
            )
        raw_out = Path(raw_str)
        is_win = _is_windows()
        if "\x00" in raw_str or ".." in raw_out.parts:
            return job_problem(
                "open_folder_unsafe_target",
                message("open_folder_unsafe_target", lang, path=raw_str),
                400,
                fix=message("open_folder_manual_fix", lang, path=raw_str),
                context={"path": raw_str},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        if is_win and raw_str.replace("/", "\\").startswith("\\\\"):
            return job_problem(
                "open_folder_unsafe_target",
                message("open_folder_unsafe_target", lang, path=raw_str),
                400,
                fix=message("open_folder_manual_fix", lang, path=raw_str),
                context={"path": raw_str},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        if is_win:
            abs_raw_out = Path(os.path.abspath(raw_str))
            if (_is_windows_remote_drive(str(abs_raw_out)) or _has_unsafe_windows_reparse_ancestor(abs_raw_out)
                    or control.is_reparse_or_symlink(abs_raw_out)):
                return job_problem(
                    "open_folder_unsafe_target",
                    message("open_folder_unsafe_target", lang, path=raw_str),
                    400,
                    fix=message("open_folder_manual_fix", lang, path=raw_str),
                    context={"path": raw_str},
                    recovery={"action": "ask_human", "side_effects": "none"},
                )
        elif control._has_symlink_ancestor(raw_out) or control.is_reparse_or_symlink(raw_out):
            return job_problem(
                "open_folder_unsafe_target",
                message("open_folder_unsafe_target", lang, path=raw_str),
                400,
                fix=message("open_folder_manual_fix", lang, path=raw_str),
                context={"path": raw_str},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        if not raw_out.exists():
            return job_problem(
                "job_output_dir_missing",
                message("job_output_dir_missing", lang, path=raw_str),
                404,
                fix=message("open_folder_manual_fix", lang, path=raw_str),
                context={"path": raw_str},
                recovery={"action": "reconcile", "side_effects": "none"},
            )
        resolved = raw_out.resolve()
        if not resolved.is_dir():
            return job_problem(
                "job_output_dir_missing",
                message("job_output_dir_missing", lang, path=str(resolved)),
                404,
                fix=message("open_folder_manual_fix", lang, path=str(resolved)),
                context={"path": str(resolved)},
                recovery={"action": "reconcile", "side_effects": "none"},
            )
        resolved_str = str(resolved)
        if is_win and resolved_str.replace("/", "\\").startswith("\\\\"):
            return job_problem(
                "open_folder_unsafe_target",
                message("open_folder_unsafe_target", lang, path=resolved_str),
                400,
                fix=message("open_folder_manual_fix", lang, path=resolved_str),
                context={"path": resolved_str},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        if sys.platform == "darwin":
            if any(
                part.suffix.lower() in _MACOS_BLOCKED_SUFFIXES
                for part in (raw_out, *raw_out.parents, resolved, *resolved.parents)
            ):
                return job_problem(
                    "open_folder_unsafe_target",
                    message("open_folder_unsafe_target", lang, path=resolved_str),
                    400,
                    fix=message("open_folder_manual_fix", lang, path=resolved_str),
                    context={"path": resolved_str},
                    recovery={"action": "ask_human", "side_effects": "none"},
                )
        try:
            if is_win:
                _open_windows_explorer(resolved_str)
                return jsonify(opened=True, dispatched=True, path=resolved_str)
            if sys.platform == "darwin":
                proc = subprocess.run(
                    ["open", "-a", "Finder", "--", resolved_str],
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
                if proc.returncode != 0:
                    stderr_clip = jobs.redact((proc.stderr or "").strip())[:300]
                    return job_problem(
                        "open_folder_failed",
                        message("open_folder_failed", lang, code=proc.returncode, detail=stderr_clip or "Finder error", path=resolved_str),
                        500,
                        fix=f"open -a Finder -- {shlex.quote(resolved_str)}",
                        context={"path": resolved_str, "returncode": proc.returncode},
                        recovery={"action": "ask_human", "side_effects": "none"},
                    )
                return jsonify(opened=True, dispatched=True, path=resolved_str)
            xdg_bin = shutil.which("xdg-open")
            if not xdg_bin:
                return job_problem(
                    "open_folder_unavailable",
                    message("open_folder_unavailable", lang, path=resolved_str),
                    400,
                    fix=message("open_folder_manual_fix", lang, path=resolved_str),
                    context={"path": resolved_str},
                    recovery={"action": "ask_human", "side_effects": "none"},
                )
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return job_problem(
                    "open_folder_headless",
                    message("open_folder_headless", lang, path=resolved_str),
                    400,
                    fix=message("open_folder_manual_fix", lang, path=resolved_str),
                    context={"path": resolved_str},
                    recovery={"action": "ask_human", "side_effects": "none"},
                )
            proc = subprocess.Popen(
                [xdg_bin, resolved_str],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            deadline = time.monotonic() + 0.2
            rc = proc.poll()
            while rc is None and time.monotonic() < deadline:
                time.sleep(0.02)
                rc = proc.poll()
            if rc is not None:
                if rc != 0:
                    return job_problem(
                        "open_folder_failed",
                        message("open_folder_failed", lang, code=rc, detail="xdg-open exited non-zero", path=resolved_str),
                        500,
                        fix=message("open_folder_manual_fix", lang, path=resolved_str),
                        context={"path": resolved_str, "returncode": rc},
                        recovery={"action": "ask_human", "side_effects": "none"},
                    )
            else:
                threading.Thread(target=proc.wait, daemon=True).start()
            return jsonify(dispatched=True, opened=True, path=resolved_str)
        except _UnsafeExplorerPath:
            return job_problem(
                "open_folder_unsafe_target",
                message("open_folder_unsafe_target", lang, path=resolved_str),
                400,
                fix=message("open_folder_manual_fix", lang, path=resolved_str),
                context={"path": resolved_str},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            instance = uuid.uuid4().hex
            _write_correlation_trace(instance, "open_job_folder", exc, identifier=identifier)
            return job_problem(
                "open_folder_failed",
                message("open_folder_failed", lang, code=-1, detail=f"{type(exc).__name__}: {exc}", path=resolved_str),
                500,
                instance=instance,
                fix=message("open_folder_manual_fix", lang, path=resolved_str),
                context={"path": resolved_str},
                recovery={"action": "ask_human", "side_effects": "none"},
            )

    @app.get("/api/jobs/<identifier>/prefill")
    def job_prefill(identifier):
        lang = language()
        with jobs.lock:
            record = dict(jobs.find(identifier))
        try:
            fd = control.open_safe_inputs_file(record["output_dir"], "request.json")
        except FileNotFoundError:
            return job_problem(
                "job_prefill_missing",
                message("job_prefill_missing", lang),
                404,
                fix=message("job_prefill_fix", lang),
                context={"job_id": identifier, "file": "inputs/request.json"},
                recovery={"action": "reconcile", "side_effects": "none"},
            )
        except OSError as exc:
            return job_problem(
                "job_prefill_corrupt",
                message("job_prefill_corrupt", lang, detail=str(exc)),
                400,
                fix=message("job_prefill_fix", lang),
                context={"job_id": identifier, "file": "inputs/request.json"},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        max_prefill_bytes = control.SAFE_JSON_MAX_BYTES
        try:
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                st = os.fstat(handle.fileno())
                if not stat.S_ISREG(st.st_mode):
                    return job_problem(
                        "job_prefill_corrupt",
                        message("job_prefill_corrupt", lang, detail="non-regular file"),
                        400,
                        fix=message("job_prefill_fix", lang),
                        context={"job_id": identifier, "file": "inputs/request.json"},
                        recovery={"action": "ask_human", "side_effects": "none"},
                    )
                if st.st_size > max_prefill_bytes:
                    return job_problem(
                        "job_prefill_corrupt",
                        message("job_prefill_corrupt", lang, detail="file too large"),
                        400,
                        fix=message("job_prefill_fix", lang),
                        context={"job_id": identifier, "file": "inputs/request.json"},
                        recovery={"action": "ask_human", "side_effects": "none"},
                    )
                raw_bytes = handle.read(max_prefill_bytes + 1)
                if len(raw_bytes) > max_prefill_bytes:
                    return job_problem(
                        "job_prefill_corrupt",
                        message("job_prefill_corrupt", lang, detail="file too large"),
                        400,
                        fix=message("job_prefill_fix", lang),
                        context={"job_id": identifier, "file": "inputs/request.json"},
                        recovery={"action": "ask_human", "side_effects": "none"},
                    )
                saved = json.loads(raw_bytes.decode("utf-8-sig"))
        except json.JSONDecodeError as exc:
            return job_problem(
                "job_prefill_corrupt",
                message("job_prefill_corrupt", lang, detail=f"line {exc.lineno}: {exc.msg}"),
                400,
                fix=message("job_prefill_fix", lang),
                context={"job_id": identifier, "file": "inputs/request.json", "line": exc.lineno},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        except (OSError, ValueError, RecursionError) as exc:
            detail = "request.json is nested too deeply" if isinstance(exc, RecursionError) else str(exc)
            return job_problem(
                "job_prefill_corrupt",
                message("job_prefill_corrupt", lang, detail=detail),
                400,
                fix=message("job_prefill_fix", lang),
                context={"job_id": identifier, "file": "inputs/request.json"},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        from .jobs import _validate_and_pin_request
        pinned, pin_bad = _validate_and_pin_request(saved, record, check_output_dir=False, check_operation=False)
        if pin_bad or pinned is None or not valid_prefill_request(saved, record["kind"]):
            return job_problem(
                "job_prefill_corrupt",
                message("job_prefill_corrupt", lang, detail="request.json does not match job record"),
                400,
                fix=message("job_prefill_fix", lang),
                context={"job_id": identifier, "file": "inputs/request.json"},
                recovery={"action": "ask_human", "side_effects": "none"},
            )
        return jsonify(project_prefill(pinned, lang=lang))

    @app.get("/api/jobs/<identifier>/logs")
    def job_logs(identifier):
        lang = language()
        raw_offset = request.args.get("offset", "0")
        raw_limit = request.args.get("limit", "100000")
        if not _LOG_DECIMAL_RE.fullmatch(raw_offset):
            return job_problem(
                "invalid_log_offset",
                message("invalid_log_offset", lang, field="offset", value=raw_offset[:32]),
                400,
                field="offset",
                fix=message("invalid_log_offset_fix", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        if not _LOG_DECIMAL_RE.fullmatch(raw_limit):
            return job_problem(
                "invalid_log_offset",
                message("invalid_log_offset", lang, field="limit", value=raw_limit[:32]),
                400,
                field="limit",
                fix=message("invalid_log_offset_fix", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        offset = int(raw_offset)
        limit = int(raw_limit)
        if not (4096 <= limit <= 262144):
            return job_problem(
                "invalid_log_offset",
                message("invalid_log_offset", lang, field="limit", value=raw_limit[:32]),
                400,
                field="limit",
                fix=message("invalid_log_offset_fix", lang),
                recovery={"action": "fix_input", "side_effects": "none"},
            )
        generation = request.args.get("generation") or None
        return jsonify(jobs.read_log_chunk(identifier, offset=offset, limit=limit, generation=generation))

    @app.post("/api/jobs/<identifier>/resume")
    def resume_job(identifier):
        body, err = _optional_json_object()
        if err is not None:
            return err
        intent = body.get("intent")
        op_id = body.get("operation_id")
        if op_id is not None:
            op_id = text(op_id, "operation_id")
        with jobs.lock:
            env_snapshot = dict(env)
        return jsonify(jobs.resume(identifier, env_snapshot, intent=intent, operation_id=op_id))

    @app.post("/api/jobs/<identifier>/frames/<key>")
    def regenerate_frame(identifier, key):
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("frame", values, "object")
        for field in values:
            if field not in ("prompt", "character_reference_paths"):
                invalid("frame", field, "choice")
        characters = array(values["character_reference_paths"], "character_reference_paths") if "character_reference_paths" in values else None
        with jobs.lock:
            return jsonify(jobs.edit_frame(identifier, key, values.get("prompt"), dict(env), characters))

    @app.post("/api/jobs/<identifier>/frames/<key>/unlock")
    def unlock_frame(identifier, key):
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("frame", values, "object")
        for field in values:
            if field not in ("confirmed_not_accepted", "unlock_token"):
                invalid("frame", field, "choice")
        if values.get("confirmed_not_accepted") is not True:
            raise InputError("frame_unlock_confirm_required")
        raw_token = values.get("unlock_token")
        if not isinstance(raw_token, str) or not raw_token.strip():
            invalid("frame", "unlock_token", "text")
        return jsonify(jobs.unlock_frame(identifier, key, raw_token.strip()))

    @app.get("/api/jobs/<identifier>/characters/<int:index>")
    def character_reference(identifier, index):
        from .storyboard import character_references
        with jobs.lock:
            record = dict(jobs.find(identifier))
            if record["kind"] != "film":
                raise InputError("not_found", value=index)
            out = Path(record["output_dir"])
        req_path = control.safe_inputs_child(out, "request.json")
        saved, req_bad = control.safe_read_json(req_path, require_dict=True) if req_path is not None else (None, True)
        if req_bad or saved is None:
            raise InputError("film_invalid", detail="unreadable request.json")
        if not isinstance(saved.get("output_dir"), str) or not saved["output_dir"].strip():
            raise InputError("film_invalid", detail="invalid request.json")
        from .jobs import _allow_frame_failure_downgrade, _validate_and_pin_request
        safe_saved, pin_bad = _validate_and_pin_request(
            saved,
            record,
            allow_frame_failure_downgrade=_allow_frame_failure_downgrade(out, saved, record),
        )
        if pin_bad or safe_saved is None:
            raise InputError("film_invalid", detail="invalid request.json")
        references = character_references(safe_saved, identifier)
        if index >= len(references) or not references[index]["url"]:
            raise InputError("not_found", value=index)
        path = Path(references[index]["path"])
        return send_verified_image(path)

    @app.get("/api/jobs/<identifier>/frames/<key>/references/<int:index>")
    def frame_reference(identifier, key, index):
        from .storyboard import _film_source_name, frame_records, load_film_safe
        with jobs.lock:
            record = dict(jobs.find(identifier))
            if record["kind"] != "film":
                raise InputError("not_found", value=key)
            out = Path(record["output_dir"])
        match = re.fullmatch(r"s(\d+)-(\d+)", key)
        if not match:
            raise InputError("not_found", value=f"{key}/{index}")
        seg_idx, shot_idx = int(match.group(1)) - 1, int(match.group(2)) - 1
        req_path = control.safe_inputs_child(out, "request.json")
        saved, req_bad = control.safe_read_json(req_path, require_dict=True) if req_path is not None else (None, True)
        if req_bad or saved is None:
            raise InputError("film_invalid", detail="unreadable request.json")
        if (
            not isinstance(saved.get("output_dir"), str)
            or not saved["output_dir"].strip()
            or saved.get("frames") not in ("shot", "first", "none")
        ):
            raise InputError("film_invalid", detail="invalid request.json")
        from .jobs import _allow_frame_failure_downgrade, _validate_and_pin_request
        safe_saved, pin_bad = _validate_and_pin_request(
            saved,
            record,
            allow_frame_failure_downgrade=_allow_frame_failure_downgrade(out, saved, record),
        )
        if pin_bad or safe_saved is None:
            raise InputError("film_invalid", detail="invalid request.json")
        try:
            source_name = _film_source_name(out, bool(safe_saved["demo"]))
            script = load_film_safe(out, source_name, check_images=False, normalized_times=True, enforce_limit=False)
            planned = film.plan(script["shots"], enforce_limit=False)
            if not (0 <= seg_idx < len(planned)):
                raise InputError("not_found", value=f"{key}/{index}")
            segment = planned[seg_idx]
            if not any(p["kind"] == "frame" and p["shot"] == shot_idx for p in film.refs(script, segment, safe_saved["frames"])):
                raise InputError("not_found", value=f"{key}/{index}")
            who = [c for c in script.get("cast") or [] if film.in_shots(c, [segment["shots"][shot_idx]])]
            default_char_paths = [g["path"] for g in film.group_cast_by_picture(who, script.get("cast") or [])]
        except InputError:
            raise
        except (SystemExit, film.FilmValidationError, OSError, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
            raise InputError("film_invalid", detail=str(exc)) from exc
        allowed = {Path(c["picture"]).resolve() for c in script.get("cast") or [] if c.get("picture")}
        if script.get("board"):
            allowed.add(Path(script["board"]).resolve())
        fe_path = control.safe_inputs_child(out, "frame-edit.json")
        if fe_path is None:
            raise InputError("film_invalid", detail="unsafe frame-edit.json")
        pending_frame, fe_bad = control.safe_read_json(fe_path, require_dict=True)
        if fe_bad:
            raise InputError("film_invalid", detail="invalid frame-edit.json")
        pending_frame = pending_frame or {}
        active_pending = pending_frame if pending_frame and not pending_frame.get("applied") and pending_frame.get("key") == key else {}
        raw_characters = active_pending.get("character_reference_paths") if "character_reference_paths" in active_pending else frame_records(safe_saved).get(key, {}).get("character_reference_paths", default_char_paths)
        if raw_characters is None:
            raw_characters = []
        if not isinstance(raw_characters, list) or any(not isinstance(path, str) for path in raw_characters):
            raise InputError("film_invalid", detail="invalid character_reference_paths")
        characters = film.deduplicate_paths(raw_characters)
        ref_paths = ([script["board"]] if script.get("board") else []) + list(characters)
        if not (0 <= index < len(ref_paths)):
            raise InputError("not_found", value=f"{key}/{index}")
        path = Path(ref_paths[index]).resolve()
        if path not in allowed or not path.is_file():
            raise InputError("not_found", value=f"{key}/{index}")
        return send_verified_image(path)

    @app.post("/api/jobs/<identifier>/continue")
    def continue_film(identifier):
        confirmation = request.get_json()
        if not isinstance(confirmation, dict):
            raise InputError("review_request")
        with jobs.lock:
            env_snapshot = dict(env)
        return jsonify(jobs.continue_film(identifier, env_snapshot, confirmation))

    @app.post("/api/jobs/<identifier>/segments/<int:number>/regenerate")
    def regenerate_segment(identifier, number):
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("segment", values, "object")
        with jobs.lock:
            env_snapshot = dict(env)
        edited = any(key in values for key in ('prompt', 'prompt_format', 'prompt_version'))
        return jsonify(jobs.start_video_operation(identifier, 'segment', env_snapshot, values.get('version'), number,
            prompt=values.get('prompt'), prompt_format=values.get('prompt_format', '') if edited else None,
            prompt_version=values.get('prompt_version', '') if edited else None))

    @app.post("/api/jobs/<identifier>/segments/<int:number>/rewrite")
    def rewrite_segment(identifier, number):
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("segment", values, "object")
        with jobs.lock:
            edited = any(key in values for key in ('prompt', 'prompt_format', 'prompt_version'))
            fmt = values['prompt_format'] if 'prompt_format' in values else ('source' if edited else None)
            return jsonify(jobs.start_video_operation(identifier, 'rewrite_segment', dict(env), None, number,
                prompt=values.get('prompt'), prompt_format=fmt,
                prompt_version=values.get('prompt_version', '') if edited else None, edited=edited))

    @app.post("/api/jobs/<identifier>/segments/rewrite")
    def rewrite_prompts(identifier):
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("segment", values, "object")
        with jobs.lock:
            return jsonify(jobs.start_video_operation(identifier, 'rewrite_prompts', dict(env), None,
                scope=values.get('scope', 'missing')))

    @app.post("/api/jobs/<identifier>/assemble")
    def assemble_film(identifier):
        values = request.get_json()
        if not isinstance(values, dict):
            invalid("assembly", values, "object")
        with jobs.lock:
            return jsonify(jobs.start_video_operation(identifier, "assemble", dict(env), values.get("version")))

    @app.get("/api/jobs/<identifier>/files/<path:name>")
    def artifact(identifier, name):
        from . import segments
        kind = ARTIFACT_TYPES.get(Path(name).suffix.lower())
        whitelisted = bool(kind and segments.is_safe_artifact_name(name))
        # The worker is a separate process. Pin an opened file, then validate that
        # descriptor; a path/version check alone races with atomic replacement.
        for _ in range(2):
            with jobs.lock:
                record = jobs.find(identifier)
                out = Path(record['output_dir'])
            context = segments.artifact_context(out)
            raw_pending_files = context['pending'].get('files') if isinstance(context.get('pending'), dict) else None
            mapped = bool(
                kind
                and segments.is_safe_pending_artifact_key(name)
                and isinstance(raw_pending_files, dict)
                and name in raw_pending_files
            )
            source = segments.visible_file(out, name, context, request.args.get('v')) if whitelisted or mapped else None
            if not source or control.is_reparse_or_symlink(source):
                break
            fd = -1
            try:
                # Artifact publication returns absolute paths. Check the job root
                # before resolving platform aliases and casing differences.
                if control._has_symlink_ancestor(out) or control.is_reparse_or_symlink(control._normalize_platform_root_alias(out)):
                    break
                root = out.resolve() if os.name == "nt" else control._normalize_platform_root_alias(out)
                fd, file_stat = control.open_safe_regular_file(root, _artifact_relative_path(source, root))
                stream = os.fdopen(fd, 'rb')
                fd = -1
            except FileNotFoundError:
                continue  # Publication removed/replaced this path; resolve once more.
            except (OSError, ValueError):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                break
            token = f'{file_stat.st_mtime_ns}:{file_stat.st_size}'
            expected = request.args.get('v') or segments.file_version(source, out, context)
            if expected and ((expected != token) if ':' in expected else (expected != token.split(':')[0])):
                stream.close()
                continue
            try:
                if kind in ('report', 'file') or (not whitelisted and source.suffix == '.txt'):
                    with stream:
                        content = jobs.redact(stream.read().decode('utf-8', errors='replace'))
                    return app.response_class(content, mimetype='text/plain')
                response = send_file(stream, download_name=Path(name).name, conditional=False,
                                     as_attachment=request.args.get('download') == '1')
                response.content_length = file_stat.st_size
                response.last_modified = file_stat.st_mtime
                response.set_etag(token)
                response.make_conditional(request.environ, accept_ranges=True, complete_length=file_stat.st_size)
                response.call_on_close(stream.close)
                return response
            except BaseException:
                stream.close()
                raise
        raise InputError('not_found', value=name)

    return app
