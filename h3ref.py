#!/usr/bin/env python3
"""H3 参考图出片：像给 Seedance 写提示词、给参考图那样，在 RunningHub 上用 MiniMax H3 出视频。

    python h3ref.py one --prompt 提示词.txt --image 角色.jpg [--image 场景.jpg …] --seconds 12 --aspect 9:16 --out jobs/试一条
    python h3ref.py film jobs/<任务名> --film film.json [--frames shot|first|none]
    python h3ref.py film jobs/<任务名>                 # 断了接着跑；--redo 2 给第 2 段换种子重跑
    python h3ref.py rewrite --prompt 提示词.txt --images 3 --seconds 12 --aspect 9:16   # 只改写，不出片
    python h3ref.py account                           # RunningHub 余额和在跑任务

one：一条 5–15 秒的片段。提示词用中文写，参考图按「参考图片1、参考图片2…」的顺序点名，和给 Seedance 的一样；
工具先把它改写成 MiniMax 官方的六段式英文，再提交。已经是六段式的提示词原样提交。
film：一份分镜脚本（格式见 examples/film.example.json）出整条片：切段、每镜分镜图、改写、生成、查烧字幕、拼片。
"""
import argparse
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

if __name__ == "__main__" and sys.argv[1:2] == ["preflight"]:
    # The read-only command must run before generation imports seed the environment.
    sys.dont_write_bytecode = True
    from h3ref.preflight import cli

    raise SystemExit(cli(sys.argv[2:]))


from h3ref import preflight  # noqa: E402
from h3ref import check, comfy, config, control, film, frames, http, media, rewrite, rh  # noqa: E402
from h3ref.i18n import message  # noqa: E402


def _probe_video_duration(path: Path) -> float:
    try:
        return media.duration(path, require_video=True)
    except subprocess.CalledProcessError as exc:
        if not film.is_corrupt_media_tail_error(exc):
            raise
        return 0.0


def cmd_one(a):
    out = film.validated_job_dir(Path(a.out))
    out.mkdir(parents=True, exist_ok=True)
    with film.hold_posix_worker_lock(out):
        _cmd_one_locked(a, out)


def _cmd_one_locked(a, out: Path):
    pause_check = control.make_pause_checker(out)
    state_file = out / "state.json"
    state, state_bad = control.safe_read_state_json(state_file, require_dict=True)
    if state_bad:
        raise OSError(f"Unreadable state: {state_file}")
    st = state or {}
    film._recover_submit_backups(out, target_status_fn=lambda _: st, single=True)
    prior_phase = st.get("phase")

    def save(*, durable=False):
        payload = json.dumps(st, ensure_ascii=False, indent=1)
        max_bytes = control.effective_state_json_max_bytes()
        if len(payload.encode("utf-8")) > max_bytes:
            raise OSError(f"State file exceeds {max_bytes} bytes: {state_file}")
        control.atomic_write_text_safe(state_file, payload)
        if durable:
            control.fsync_directory(out)

    clip = out / "clip.mp4"
    drain_only = os.environ.get("H3_DRAIN_ONLY") == "1"
    t0 = time.time()

    def check_clip_subtitles():
        if (not drain_only and config.SUBTITLE_CHECKS_ENABLED and not st.get("subtitles")
                and (any(ord(ch) > 0x2E80 for ch in (st.get("h3") or "")) or a.check)):
            st["subtitles"] = check.subtitles(clip, should_pause=pause_check)
            save()
            if (st.get("subtitles") or {}).get("burned_text"):
                print(message("one_burned_subtitles", text=st["subtitles"].get("text")))

    def finish_video(dur):
        st.pop("phase", None)
        st.pop("media_task", None)
        st.update(file=str(clip), wall_s=round(time.time() - t0), submission_unknown=False)
        save(durable=True)
        film._retire_submit_backups(clip, key="clip", duration=dur)
        check_clip_subtitles()
        cost_label = f"¥{st['cny']:.3f}" if st["billing_complete"] is True and st.get("cny") is not None else "—"
        print(f"成片 {clip}，{dur:.1f} 秒，{cost_label}，GPU {st.get('run_s')} 秒")

    if st.get("terminal_failed"):
        raise RuntimeError(message("one_terminal_failed", path=state_file))
    if (prior_phase != "download" and film.video_download_recorded(st)
            and control.require_nonempty_regular_file(out, clip.name)):
        film._retire_submit_backups(clip, key="clip")
        check_clip_subtitles()
        return
    resumed_task = bool(st.get("task"))
    bound_clip = resumed_task and (st.get("media_task") == st["task"] or st.get("file") == str(clip))
    if (prior_phase == "download" and bound_clip and isinstance(st.get("billing_complete"), bool)
            and not st.get("submission_unknown") and not film.has_prior_billing(st)
            and control.require_nonempty_regular_file(out, clip.name)):
        # The download phase and its settled billing were saved before publication.
        dur = _probe_video_duration(clip)
        if dur > 0:
            finish_video(dur)
            return
        control.safe_unlink_child(out, clip.name)
        control.fsync_directory(out)
    if drain_only and not st.get("task"):
        raise control.JobPaused(control_path=control.control_file(out))
    if not st.get("task"):
        control.check_pause(out, should_pause=pause_check)
    images = [Path(p).expanduser().resolve() for p in a.image]
    if not st.get("task"):
        for p in images:
            if not p.is_file():
                raise SystemExit(f"找不到参考图：{p}")
    if not st.get("h3") and not st.get("task"):
        control.check_pause(out, should_pause=pause_check)
        text = Path(a.prompt).read_text(encoding="utf-8")
        if rewrite.is_rewritten(text):
            issues = rewrite.cached_problems(text, len(images))
            if issues:
                raise rewrite.RewriteError("; ".join(issues))
            st["h3"] = rewrite.strip_h3_wrappers(text)
        else:
            with control.admission_scope(pause_check):
                st["h3"] = rewrite.rewrite(text, len(images), a.seconds, a.aspect)
        (out / "prompt.h3.txt").write_text(st["h3"], encoding="utf-8")
        save()
        print("改写好了：", out / "prompt.h3.txt")
    provider_name = (
        str(st.get("provider") or "runninghub").strip().lower()
        if (st.get("task") or st.get("submission_unknown"))
        else config.video_settings()["provider"]
    )
    backend = comfy if provider_name == "comfyui" else rh
    endpoint_url = str(st.get("comfyui_url") or "").strip() or None
    if not st.get("task"):
        control.check_pause(out, should_pause=pause_check)
        if st.get("submission_unknown"):
            unknown_key = "comfy_submission_unknown" if provider_name == "comfyui" else "submission_unknown"
            raise RuntimeError(message(unknown_key, number=1, path=state_file))
        if provider_name == "comfyui":
            endpoint_url = film._select_single_comfy_endpoint(log=lambda detail: print(detail, flush=True))
        ep_kw = film._comfy_endpoint_kwargs(endpoint_url) if provider_name == "comfyui" else {}
        control.check_pause(out, should_pause=pause_check)
        with control.admission_scope(pause_check):
            if provider_name == "comfyui":
                names = comfy.upload_many(images, **ep_kw)
            else:
                names = backend.upload_many(images) if hasattr(backend, "upload_many") else [backend.upload(p) for p in images]
        st["seed"] = a.seed if a.seed is not None else random.randrange(10 ** 14, 10 ** 15)
        g = backend.graph(st["h3"], names, a.seconds, a.aspect, st["seed"])
        persisted_unknown = False
        prior_st = dict(st)
        stashed = {"file": None, **film._stash_billing(prior_st, segment=True)}
        if (not prior_st.get("file") and prior_st.get("cny") is None
                and control.require_nonempty_regular_file(out, clip.name)):
            stashed = film._stash_billing({**prior_st, "file": str(clip), "billing_complete": False}, segment=True)

        def record_submission(unknown):
            nonlocal persisted_unknown
            previous = dict(st)
            if unknown:
                st.update(stashed)
            else:
                for field in stashed:
                    if field in prior_st:
                        st[field] = prior_st[field]
                    else:
                        st.pop(field, None)
            st["provider"] = provider_name
            if provider_name == "comfyui" and endpoint_url:
                st["comfyui_url"] = endpoint_url
                key_fp = comfy.key_fingerprint(comfy.key_for_endpoint(endpoint_url, config.comfy_key()))
                if key_fp:
                    st["comfyui_key_fp"] = key_fp
            st["submission_unknown"] = unknown
            try:
                save(durable=True)
            except BaseException:
                st.clear()
                st.update(previous)
                raise
            persisted_unknown = unknown

        control.check_pause(out, should_pause=pause_check)
        with control.admission_scope(pause_check):
            names = [clip.name] if control.safe_child_exists(out, clip.name) else []
            with film._protect_submit_media(out, "clip", names, submission_unknown=lambda: persisted_unknown) as backup:
                task = backend.submit_with_retry(
                    g,
                    log=lambda detail: print(detail, flush=True),
                    record_submission=record_submission,
                    **ep_kw,
                )
                if not task:
                    raise RuntimeError("Empty task ID for clip.mp4")
        before_accept = dict(st)
        st.update(stashed, task=task, media_task=task)
        st["provider"] = provider_name
        if provider_name == "comfyui" and endpoint_url:
            st["comfyui_url"] = endpoint_url
            key_fp = comfy.key_fingerprint(comfy.key_for_endpoint(endpoint_url, config.comfy_key()))
            if key_fp:
                st["comfyui_key_fp"] = key_fp
        st["phase"] = "poll"
        st["submission_unknown"] = False
        try:
            save(durable=True)
        except BaseException:
            if not film.accepted_task_saved(state_file, task):
                st.clear()
                st.update(before_accept)
            try:
                print(f"Accepted task {task} for clip.mp4; state save failed", file=sys.stderr)
            except OSError:
                pass
            raise
        if backup is not None:
            try:
                film._mark_submit_backup_committed(backup)
            except OSError as exc:
                print(message("film_assembly_cleanup_failed", path=backup, detail=exc), file=sys.stderr)
        print(f"已提交，预计 ¥{backend.estimate_cny(a.seconds)}、4–6 分钟", flush=True)
    else:
        if provider_name == "comfyui":
            vcfg = film._safe_video_settings(drain_only=drain_only)
            endpoint_url = str(st.get("comfyui_url") or "").strip() or (vcfg["comfyui_url"] or None)
            if endpoint_url and film._is_trycloudflare_url(endpoint_url):
                cur_urls = vcfg["comfyui_urls"]
                if endpoint_url not in cur_urls:
                    for cand in cur_urls:
                        if cand == endpoint_url or not film._is_trycloudflare_url(cand):
                            continue
                        try:
                            comfy.assert_resume_endpoint_key_allowed(
                                cand, expected_key_fp=st.get("comfyui_key_fp"), allow_invalid_config=drain_only
                            )
                        except RuntimeError:
                            continue
                        if comfy.has_task(st["task"], base_url=cand):
                            print(f"重定位任务：{comfy.endpoint_label(endpoint_url)} -> {comfy.endpoint_label(cand)}", flush=True)
                            endpoint_url = cand
                            st["comfyui_url"] = cand
                            save()
                            break
            comfy.assert_resume_endpoint_key_allowed(
                endpoint_url, expected_key_fp=st.get("comfyui_key_fp"), allow_invalid_config=drain_only
            )
    provider_name = str(st.get("provider") or "runninghub").strip().lower()
    backend = comfy if provider_name == "comfyui" else rh
    if provider_name == "comfyui" and not endpoint_url:
        endpoint_url = str(st.get("comfyui_url") or "").strip() or (film._safe_video_settings(drain_only=drain_only)["comfyui_url"] or None)
    if drain_only and provider_name == "comfyui" and (
        not endpoint_url or (config.comfy_requires_api_key(endpoint_url) and not config.comfy_key())
    ):
        raise control.JobPaused(control_path=control.control_file(out))
    ep_kw = film._comfy_endpoint_kwargs(endpoint_url, drain_only=drain_only) if provider_name == "comfyui" else {}
    multi_node = provider_name == "comfyui" and len(film._safe_video_settings(drain_only=drain_only)["comfyui_urls"]) > 1
    poll_interval = 5 if provider_name == "comfyui" else 20
    poll_limit = 1440 if provider_name == "comfyui" else 360
    last_progress_sig = None
    last_progress_log = 0.0
    last_progress_save = 0.0
    saw_running = False
    if not st.get("phase") and not (bound_clip and control.require_nonempty_regular_file(out, clip.name)):
        st["phase"] = "poll"
        save()
    for _ in range(poll_limit):
        try:
            res = backend.poll(st["task"], **ep_kw) if provider_name == "comfyui" else backend.poll(st["task"])
        except config.MissingConfiguration as exc:
            if not drain_only:
                raise
            raise control.JobPaused(control_path=control.control_file(out)) from exc
        if res["state"] != "running":
            break
        if not res.get("unconfirmed"):
            saw_running = True
            if not st.get("phase"):
                st["phase"] = "poll"
                save()
        if provider_name == "comfyui":
            now = time.time()
            elapsed = max(0.0, now - t0)
            live_info = res if "stage" in res else comfy.live_progress(st["task"], queued=bool(res.get("queued")), **ep_kw)
            prog = comfy.progress_payload(live_info, elapsed_s=elapsed, endpoint=endpoint_url if multi_node else None)
            sig = (prog["stage"], prog["step"], prog["max_steps"], prog["queue_position"])
            if sig != last_progress_sig or (now - last_progress_save) >= 15.0:
                st["live_progress"] = prog
                save()
                last_progress_save = now
            if sig != last_progress_sig or (now - last_progress_log) >= 20.0:
                print(f"进度：{comfy.format_progress(live_info, elapsed_s=elapsed, include_node=multi_node)}", flush=True)
                last_progress_sig = sig
                last_progress_log = now
        time.sleep(poll_interval)
    else:
        label = "ComfyUI" if provider_name == "comfyui" else "RunningHub"
        raise RuntimeError(f"{label} 轮询超时：{st['task']}")
    if "live_progress" in st:
        st.pop("live_progress", None)
        save()
    incoming = {"cny": res.get("cny"), "coins": res.get("coins"), "run_s": res.get("run_seconds"),
                "billing_complete": res.get("billing_complete", True) is True}
    task_media = bound_clip and not saw_running and prior_phase in (None, "download")
    if res["state"] == "failed":
        moderated = res.get("moderation_failed") or frames.is_moderation_error(res.get("error"))
        try:
            has_live_clip = control.require_nonempty_regular_file(out, clip.name)
            readable_clip = has_live_clip
        except OSError:
            has_live_clip, readable_clip = True, False
        dur = _probe_video_duration(clip) if task_media and readable_clip and not moderated else 0
        if dur <= 0:
            if task_media and readable_clip:
                control.safe_unlink_child(out, clip.name)
                control.fsync_directory(out)
            if (has_live_clip and st.get("cny") is None) or st.get("billing_complete") is False:
                incoming["billing_complete"] = False
            if incoming["cny"] is None:
                incoming.pop("cny")
            billing = film._settled_billing(st, incoming, st["task"], resumed=resumed_task, segment=True)
            film.clear_prior_billing(st)
            st.pop("media_task", None)
            st.update(file=None, phase=None, terminal_failed=True, submission_unknown=False, error=res.get("error"), **billing)
            save(durable=True)
            raise RuntimeError(message("one_terminal_failed", path=state_file))
        incoming["billing_complete"] = False
        st.pop("error", None)
    else:
        if frames.finite_nonnegative_number(incoming["cny"]) is None:
            incoming["billing_complete"] = False
        had_prior = film.has_prior_billing(st)
        billing = film._settled_billing(st, incoming, st["task"], resumed=resumed_task, segment=True)
        film.clear_prior_billing(st)
        has_clip = control.has_nonempty_regular_file(out, clip.name)
        already_bound = not resumed_task or (task_media and not had_prior and st.get("media_task") == st["task"])
        if not already_bound or not film.video_download_recorded(st) or not has_clip:
            st["file"] = None
        if not already_bound:
            st.pop("media_task", None)
        st.update(phase="download", **billing)
        save(durable=True)

        def bind_download():
            st["media_task"] = st["task"]
            save(durable=True)

        film._publish_video_download(res["url"], clip, key="clip", provider=provider_name,
                                     bind=None if already_bound else bind_download)
        dur = _probe_video_duration(clip)
    if dur <= 0:
        control.safe_unlink_child(out, clip.name)
        st["file"] = None
        save(durable=True)
        raise RuntimeError(f"下载的成片无效（时长 {dur:.1f}s）：{clip}")
    billing = film._settled_billing(st, incoming, st["task"], resumed=resumed_task, segment=True)
    film.clear_prior_billing(st)
    st.update(billing)
    finish_video(dur)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("one", help="一条 5–15 秒的片段")
    o.add_argument("--prompt", required=True, help="提示词文件（中文 Seedance 写法，或者已经是六段式）")
    o.add_argument("--image", action="append", default=[], help="参考图，按 参考图片1、2… 的顺序，最多 9 张")
    o.add_argument("--seconds", type=int, default=12)
    o.add_argument("--aspect", default="9:16", choices=list(config.SIZES))
    o.add_argument("--seed", type=int)
    o.add_argument("--check", action="store_true", help=message("subtitle_check_help" if config.SUBTITLE_CHECKS_ENABLED else "subtitle_check_paused_help"))
    o.add_argument("--out", required=True, help="输出目录（断了再跑同一个目录会接着查结果）")
    f = sub.add_parser("film", help="一份分镜脚本出整条片")
    f.add_argument("job", type=Path)
    f.add_argument("--film", type=Path)
    f.add_argument("--frames", default="shot", choices=["shot", "first", "none"])
    f.add_argument("--no-optimize-storyboard", dest="optimize_storyboard", action="store_false", default=True,
                   help=message("optimize_storyboard_help"))
    f.add_argument("--redo", type=int, action="append", default=[], help="给第 N 段换种子重跑（可以写多次）")
    r = sub.add_parser("rewrite", help="只把提示词改写成 H3 官方格式")
    r.add_argument("--prompt", required=True)
    r.add_argument("--images", type=int, required=True)
    r.add_argument("--seconds", type=int, default=12)
    r.add_argument("--aspect", default="9:16", choices=list(config.SIZES))
    preflight.add_cli_arguments(sub.add_parser("preflight", help=message("dialogue_cli_help")))
    sub.add_parser("account", help="RunningHub 余额")
    a = ap.parse_args()
    if a.cmd == "one":
        if not 1 <= len(a.image) <= config.MAX_IMAGES:
            raise SystemExit(f"--image 要 1 到 {config.MAX_IMAGES} 张")
        if not config.MIN_SECONDS <= a.seconds <= config.MAX_SECONDS:
            raise SystemExit("--seconds 只能是 5 到 15")
        try:
            cmd_one(a)
        except control.JobPaused as exc:
            control.emit_paused_diagnostic(exc, job_dir=control._normalize_platform_root_alias(Path(a.out)))
            raise SystemExit(control.EXIT_CODE_PAUSED) from exc
    elif a.cmd == "preflight":
        raise SystemExit(preflight.cli(sys.argv[2:]))
    elif a.cmd == "film":
        try:
            film.run(
                a.job, a.film, a.frames, a.redo,
                resume_frame_tasks=True,
                optimize_storyboard=a.optimize_storyboard,
                drain_only=(os.environ.get("H3_DRAIN_ONLY") == "1"),
            )
        except control.JobPaused as exc:
            control.emit_paused_diagnostic(exc, job_dir=control._normalize_platform_root_alias(a.job))
            raise SystemExit(control.EXIT_CODE_PAUSED) from exc
        except film.FilmValidationError as exc:
            raise SystemExit(str(exc)) from exc
        failed = film.Job(a.job).state.get("frame_failures") or []
        if failed:
            raise SystemExit(message("frames_cli_incomplete", keys=", ".join(failed), path=a.job / "state.json"))
    elif a.cmd == "rewrite":
        print(rewrite.rewrite(Path(a.prompt).read_text(encoding="utf-8"), a.images, a.seconds, a.aspect))
    else:
        if config.video_settings()["provider"] == "comfyui":
            print(comfy.account())
        else:
            acc = rh.account()
            print({k: acc.get(k) for k in ("remainCoins", "remainMoney", "currentTaskCounts") if k in acc})


if __name__ == "__main__":
    main()
