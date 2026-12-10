import errno
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from types import SimpleNamespace

from h3ref import colab_runtime, control, film, frames, media
from workbench import inputs, instance, jobs, server
from scripts import prepare_downgrade


class BackendPassOne(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name).resolve()
        (self.out / "inputs").mkdir()
        (self.out / "clips").mkdir()

    def test_r5p1_copy_syncs_destination_directory(self):
        source = self.out / "inputs" / "source"
        source.write_bytes(b"pixels")
        target = self.out / "clips" / "copy"
        observations = []

        def sync(fd):
            observations.append((os.path.samestat(os.fstat(fd), target.parent.stat()), target.exists()))

        with mock.patch.object(os, "fsync", side_effect=sync):
            control.atomic_copy_regular_file(source.parent, source.name, target)
        expected = [(False, False)]
        if control._supports_posix_dir_fd_ops():
            expected.append((True, True))
        self.assertEqual(observations, expected)

    def test_r5p1_staged_publish_ignores_only_unsupported_sync(self):
        source = self.out / "inputs" / "source"
        source.write_bytes(b"media")
        target = self.out / "clips" / "copy"
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.EIO, "write error")):
            with self.assertRaises(OSError):
                control.publish_staged_regular_file(source, target)
        self.assertFalse(target.exists())
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")):
            control.publish_staged_regular_file(source, target)
        self.assertEqual(target.read_bytes(), b"media")

    def test_r5p1_download_persists_before_tail_and_retries_locally(self):
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", provider="runninghub", manual_rewrite=True)
        status = {"state": "done", "url": "offline", "cny": 1.5, "billing_complete": "true"}
        with mock.patch.object(film.rh, "poll", return_value=status), mock.patch.object(
            film.http, "download", side_effect=lambda _, out: out.write_bytes(b"video")
        ), mock.patch.object(media, "last_frame", side_effect=RuntimeError("tail interrupted")):
            with self.assertRaisesRegex(RuntimeError, "tail interrupted"):
                film._generate_segment(job, {}, {"idx": 0}, [])
        job = film.Job(self.out)
        saved = job.state["segs"]["0"]
        self.assertEqual((saved["phase"], saved.get("cny")), ("tail", 1.5))
        self.assertIs(saved["billing_complete"], False)
        self.assertNotIn("manual_rewrite", saved)
        with mock.patch.object(film.rh, "poll", side_effect=AssertionError("polled again")), mock.patch.object(
            media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")
        ):
            result = film._generate_segment(job, {}, {"idx": 0}, [])
        self.assertNotIn("phase", result)

    def test_r5p1_bound_download_survives_expired_remote_history(self):
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", media_task="paid", provider="runninghub", clip_prompts={"h3": "old"})
        (self.out / "clips" / "seg1.mp4").write_bytes(b"complete video")
        with mock.patch.object(film.rh, "poll", return_value={"state": "failed", "error": "expired"}), mock.patch.object(
            media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")
        ), mock.patch.object(media, "duration", return_value=8):
            result = film._generate_segment(job, {}, {"idx": 0}, [])
        self.assertIs(result["billing_complete"], False)
        self.assertIsNone(result["cny"])
        self.assertNotIn("clip_prompts", result)

    def test_r5p1_malformed_probe_is_offline(self):
        for payload in ({"devices": 1}, {"devices": [1]}, []):
            with self.subTest(payload=payload), mock.patch.object(colab_runtime, "_probe_json", return_value=(200, payload)):
                self.assertFalse(colab_runtime._probe_single_node("http://localhost:8188", "")["online"])

    def test_r5p1_probe_exception_isolated_to_its_node(self):
        first = "http://localhost:8188"
        second = "http://localhost:8189"
        options = {"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": f"{first},{second}"}

        def probe(url, *_args, **_kwargs):
            if url == first:
                raise ValueError("invalid node response")
            return {"url": url, "online": True, "devices": []}

        with mock.patch.object(colab_runtime, "_probe_single_node", side_effect=probe):
            report = colab_runtime.probe_comfyui(options)
        self.assertTrue(report["online"])
        self.assertEqual([node["online"] for node in report["nodes"]], [False, True])

    def test_r5p1_local_frame_edit_preflight_needs_no_provider(self):
        from PIL import Image

        (self.out / "inputs" / "frame-edit.json").write_text('{"revision":"frame123","task":"paid"}')
        Image.new("RGB", (1, 1)).save(self.out / "inputs" / "frame-frame123.png")
        inputs.preflight({"kind": "film", "operation": "frame", "drain_only": True,
                          "demo": False, "frames": "none", "output_dir": str(self.out),
                          "film": {"shots": [{"start": 0, "end": 6}], "cast": []}}, {})

    def test_r5p1_bound_download_still_requires_decodable_video(self):
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", media_task="paid", provider="runninghub")
        clip = self.out / "clips" / "seg1.mp4"
        clip.write_bytes(b"probe-readable video")
        with mock.patch.object(film.rh, "poll", return_value={"state": "failed", "error": "expired"}), mock.patch.object(
            media, "last_frame", side_effect=subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Invalid data found")
        ) as extract, mock.patch.object(media, "duration", return_value=8):
            with self.assertRaises(subprocess.CalledProcessError):
                film._generate_segment(job, {}, {"idx": 0}, [])
        extract.assert_called_once()
        self.assertEqual(clip.read_bytes(), b"probe-readable video")
        self.assertEqual(job.state["segs"]["0"]["phase"], "tail")
        self.assertFalse(film.segment_download_complete(self.out, 0, job.state["segs"]["0"]))

    def test_r5p1_worker_accepts_bom_state(self):
        (self.out / "state.json").write_bytes(b'\xef\xbb\xbf{"frames": {}, "segs": {}}')
        self.assertEqual(film.Job(self.out).state, {"frames": {}, "segs": {}})

    def test_r5p1_traceback_header_survives_eviction(self):
        collector = colab_runtime._BoundedTextCollector(2048)
        collector.append("x" * 2048)
        collector.append("Traceback (most recent call last):\n")
        for _ in range(25):
            collector.append("  frame\n")
        collector.append("RuntimeError: failed\n")
        collector.append("z" * 2048)
        self.assertIn("Traceback (most recent call last)", collector.text())
        self.assertIn("RuntimeError: failed", collector.text())

    def test_r5p1_windows_explorer_keeps_verified_directory_handles(self):
        target = r"C:\jobs\output"
        canonical = "\\\\?\\C:\\Jobs\\Output"
        for attributes, tag, final, drive, result in (
            (0x410, 0, canonical, 3, "unsafe"),
            (0x410, 0xA0000003, canonical, 3, "unsafe"),
            (0x410, 0xA000000C, canonical, 3, "unsafe"),
            (0x410, 0xB000001A, canonical, 3, "unsafe"),
            (0x410, 0x8000001B, canonical, 3, "unsafe"),
            (0x410, 0x9000001A, canonical, 3, "launch"),
            (0x410, 0x9000F01A, canonical, 3, "launch"),
            (0x10, 0, "\\\\?\\UNC\\host\\share", 3, "unsafe"),
            (0x10, 0, canonical, 4, "unsafe"),
            (0x10, 0, "\\\\?\\C:\\Jobs\\Other", 3, "unsafe"),
            (0x10, 0, canonical, 3, "launch"),
        ):
            with self.subTest(attributes=attributes, tag=tag, final=final, drive=drive):
                kernel = mock.Mock()
                kernel.CreateFileW.side_effect = [11, 12]

                def info(handle, info_class, output, size):
                    output[0] = attributes
                    output[1] = tag
                    return 1

                def path(handle, output, size, flags):
                    output.value = final
                    return len(final)

                kernel.GetFileInformationByHandleEx.side_effect = info
                kernel.GetFinalPathNameByHandleW.side_effect = path
                kernel.GetDriveTypeW.side_effect = [3, drive]

                def launch(*_):
                    kernel.CloseHandle.assert_not_called()
                    raise OSError("Explorer unavailable")

                with mock.patch.object(os, "startfile", create=True, side_effect=launch) as start:
                    expected = PermissionError if result == "unsafe" else OSError
                    with self.assertRaises(expected):
                        server._open_pinned_windows_explorer(target, kernel)
                if result == "launch":
                    start.assert_called_once_with(canonical[4:], "explore")
                else:
                    start.assert_not_called()
                opened = kernel.CreateFileW.call_count
                self.assertEqual(kernel.CloseHandle.call_args_list, [mock.call(i) for i in range(10 + opened, 10, -1)])
                self.assertTrue(all(call.args[1] == 0xA0 for call in kernel.CreateFileW.call_args_list))
                self.assertEqual(kernel.CreateFileW.call_args.args[2] & 4, 0)

    def test_r5p1_sidecar_read_rejects_non_dirfd_identity_change(self):
        (self.out / "inputs" / "request.json").write_text("{}")
        for open_request in (
            lambda: control.safe_read_child_bytes(self.out / "inputs", "request.json", max_bytes=64),
            lambda: os.close(control.open_safe_inputs_file(self.out, "request.json")),
        ):
            with self.subTest(operation=open_request), mock.patch.object(
                control, "_supports_posix_dir_fd_ops", return_value=False
            ), mock.patch.object(os, "supports_dir_fd", frozenset()), mock.patch.object(
                os.path, "samestat", return_value=False
            ):
                with self.assertRaises(PermissionError):
                    open_request()

    def test_r5p1_windows_atomic_write_rejects_stream_name(self):
        target = self.out / "request.json:stream"
        with mock.patch.object(control, "os", SimpleNamespace(**{**vars(os), "name": "nt"})):
            with self.assertRaisesRegex(OSError, "invalid write target"):
                control.atomic_write_bytes_safe(target, b"{}")

    def test_r5p1_instance_lock_rejects_non_dirfd_identity_change(self):
        (self.out / "server.lock").touch()
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), mock.patch.object(
            os.path, "samestat", return_value=False
        ):
            with self.assertRaises(OSError):
                os.close(instance._open_lock_file(self.out, create=False))

    def test_r5p1_tail_file_metadata_uses_open_descriptor(self):
        video = self.out / "clips" / "seg1.mp4"
        video.write_bytes(b"video")
        tail = video.with_suffix(".jpg")
        tail.write_bytes(b"old")
        path_stat = Path.stat

        def stat_without_following(path, *args, **kwargs):
            if path == tail and kwargs.get("follow_symlinks", True):
                raise AssertionError("tail metadata must come from its pinned descriptor")
            return path_stat(path, *args, **kwargs)

        with mock.patch.object(Path, "stat", stat_without_following), mock.patch.object(
            media, "ff", side_effect=lambda *args: Path(args[-1]).write_bytes(b"new")
        ):
            self.assertEqual(media.last_frame(video, tail), tail)

    def test_r5p1_sessions_fallback_rejects_oversized_result(self):
        manager = colab_runtime.ColabRuntimeManager(self.out)
        self.addCleanup(manager.close)
        with mock.patch.object(colab_runtime, "MAX_COLLECTED_BYTES", 64), mock.patch.object(
            manager, "_run_command", return_value=(0, "x" * 65)
        ):
            self.assertFalse(manager._query_sessions("colab", "oauth", force=True)["ok"])
        self.assertIsNone(manager._sessions_cache)

    def test_r5p1_downgrade_detects_unreadable_clip(self):
        with mock.patch.object(control, "open_safe_regular_file", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(ValueError, "clip.mp4 is unreadable"):
                prepare_downgrade._inspect_one(self.out, {"status": "succeeded"})

    @unittest.skipUnless(sys.platform == "darwin", "Darwin process group behavior")
    def test_r5p1_stop_reaps_zombie_leader(self):
        with subprocess.Popen(["sh", "-c", "exit 0"], start_new_session=True) as child:
            deadline = time.monotonic() + 3
            while True:
                try:
                    os.killpg(child.pid, 0)
                except PermissionError:
                    break
                self.assertLess(time.monotonic(), deadline, "child did not become a zombie")
                time.sleep(0.01)
            self.assertFalse(jobs._posix_group_alive(child.pid))
            jobs.stop_posix_group(child)
            self.assertEqual(child.returncode, 0)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin process group behavior")
    def test_r5p1_stop_signals_descendant_after_leader_exit(self):
        with subprocess.Popen(["sh", "-c", "sleep 30 & exit 0"], start_new_session=True) as child:
            try:
                self.assertEqual(child.wait(timeout=3), 0)
                self.assertTrue(jobs._posix_group_alive(child.pid))
                killpg = os.killpg
                injected = False

                def signal_group(pgid, sig):
                    nonlocal injected
                    if sig == signal.SIGKILL and not injected:
                        injected = True
                        try:
                            killpg(pgid, sig)
                        except (PermissionError, ProcessLookupError):
                            pass
                        # Reproduce the EPERM window even when launchd reaps the descendant quickly.
                        raise PermissionError(errno.EPERM, "group is exiting")
                    killpg(pgid, sig)

                with mock.patch.object(os, "killpg", side_effect=signal_group):
                    jobs.stop_posix_group(child)
                self.assertTrue(injected)
                self.assertFalse(jobs._posix_group_alive(child.pid))
            finally:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_r5p1_cross_user_group_permission_still_fails_closed(self):
        child = mock.Mock(pid=43210)
        with mock.patch.object(jobs.sys, "platform", "darwin"), mock.patch.object(
            jobs.os, "killpg", side_effect=PermissionError("foreign group")
        ), mock.patch.object(jobs, "_darwin_pgid_only_zombies_or_exiting", return_value=False, create=True):
            with self.assertRaises(PermissionError):
                jobs.stop_posix_group(child)
        child.poll.assert_called_once()

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_r5p1_orphan_falls_back_to_verified_leader_outside_group(self):
        pid = 43210
        leader = mock.Mock(side_effect=[True, False])
        with mock.patch.object(jobs, "_pid_reused", return_value=False), mock.patch.object(
            jobs, "_pid_identity_matches", return_value=True
        ), mock.patch.object(jobs, "_posix_group_alive", return_value=False), mock.patch.object(
            jobs, "process_alive", leader
        ), mock.patch.object(os, "killpg", side_effect=ProcessLookupError), mock.patch.object(os, "kill") as kill:
            jobs._terminate_verified_orphan(pid, "verified", None)
        kill.assert_called_once_with(pid, signal.SIGTERM)

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_r5p2_orphan_revalidates_leader_after_group_disappears(self):
        pid = 43210
        for identity_matches in (True, False):
            with self.subTest(identity_matches=identity_matches), mock.patch.object(
                jobs, "_pid_reused", return_value=False
            ), mock.patch.object(jobs, "_pid_identity_matches", side_effect=[True, identity_matches]), mock.patch.object(
                jobs, "_posix_group_alive", side_effect=[True, False]
            ), mock.patch.object(jobs, "process_alive", side_effect=[True, True, not identity_matches]), mock.patch.object(
                jobs, "_signal_posix_group", side_effect=ProcessLookupError
            ) as signal_group, mock.patch.object(jobs.os, "kill") as kill:
                if identity_matches:
                    jobs._terminate_verified_orphan(pid, "original")
                    kill.assert_called_once_with(pid, signal.SIGTERM)
                else:
                    with self.assertRaises(PermissionError):
                        jobs._terminate_verified_orphan(pid, "original")
                    kill.assert_not_called()
                signal_group.assert_called_once_with(pid, signal.SIGTERM)

    def test_r5p2_instance_fallback_does_not_create_through_link(self):
        target = self.out / "target"
        target.mkdir()
        linked = self.out / "alias"
        try:
            linked.symlink_to(target, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            if os.name != "nt":
                raise
            self.skipTest(f"Directory symlink unavailable: {exc}")
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False):
            with self.assertRaises(OSError):
                os.close(instance._open_lock_file(linked / "missing", create=True))
        self.assertFalse((target / "missing").exists())

    def test_r5p2_fresh_failed_task_removes_stale_clip_and_tail_before_submit(self):
        job = film.Job(self.out)
        job.put("segs", "0", h3="prompt", provider="runninghub")
        clip = self.out / "clips/seg1.mp4"
        tail = self.out / "clips/seg1-last.jpg"
        clip.write_bytes(b"old clip")
        tail.write_bytes(b"old tail")
        leftovers = []

        def submit(*args, **kwargs):
            leftovers.extend((clip.exists(), tail.exists()))
            return "fresh"

        def fail(_):
            clip.write_bytes(b"unattributed clip")
            return {"state": "failed", "error": "expired"}

        with mock.patch.object(film, "_video_provider_name", return_value="runninghub"), mock.patch.object(
            film.rh, "graph"
        ), mock.patch.object(
            film.rh, "submit_with_retry", side_effect=submit
        ), mock.patch.object(film.rh, "poll", side_effect=fail), mock.patch.object(
            media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"wrong tail")
        ) as extract:
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(job, {"aspect": "9:16"}, {"idx": 0, "seconds": 6}, [], reference_paths=[])
        self.assertEqual(leftovers, [False, False])
        self.assertTrue(job.state["segs"]["0"]["terminal_failed"])
        extract.assert_not_called()

    def test_r5p2_resumed_poll_phase_does_not_adopt_old_clip(self):
        clip = self.out / "clips/seg1.mp4"
        clip.write_bytes(b"old clip")
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", media_task="paid", phase="poll", provider="runninghub")
        with mock.patch.object(media, "duration", return_value=8.0), \
             mock.patch.object(film.rh, "poll", return_value={"state": "failed", "error": "expired"}), mock.patch.object(
            media, "last_frame"
        ) as extract, self.assertRaisesRegex(RuntimeError, "expired"):
            film._generate_segment(job, {}, {"idx": 0}, [])
        extract.assert_not_called()
        self.assertTrue(clip.exists())

    def test_r5p2_resumed_download_phase_survives_poll_interruption(self):
        (self.out / "clips/seg1.mp4").write_bytes(b"paid clip")
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", media_task="paid", phase="download", provider="runninghub")
        with mock.patch.object(film.rh, "poll", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            film._generate_segment(job, {}, {"idx": 0}, [])
        job = film.Job(self.out)
        self.assertEqual(job.state["segs"]["0"]["phase"], "download")
        with mock.patch.object(film.rh, "poll", return_value={"state": "failed", "error": "expired"}), mock.patch.object(
            media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")
        ), mock.patch.object(media, "duration", return_value=8):
            self.assertFalse(film._generate_segment(job, {}, {"idx": 0}, [])["billing_complete"])

    def test_r5p2_legacy_nonempty_tail_stays_complete(self):
        job = film.Job(self.out)
        clip = self.out / "clips/seg1.mp4"
        clip.write_bytes(b"paid clip")
        (self.out / "clips/seg1-last.jpg").write_bytes(b"completed tail")
        job.put("segs", "0", task="paid", phase="tail", file=str(clip), cny=1.25)
        self.assertFalse(film._has_inflight_task(job, {"idx": 0}))
        with mock.patch.object(media, "last_frame") as extract:
            result = film._generate_segment(job, {}, {"idx": 0}, [])
        extract.assert_not_called()
        self.assertEqual(result["cny"], 1.25)

    def test_r5p2_corrupt_tail_repolls_and_preserves_billing_on_expiry(self):
        job = film.Job(self.out)
        clip = self.out / "clips/seg1.mp4"
        clip.write_bytes(b"truncated")
        billing = {"cny": 1.25, "coins": 20, "run_s": 8, "billing_complete": True}
        job.put("segs", "0", task="paid", phase="tail", file=str(clip), provider="runninghub", **billing)
        with mock.patch.object(film.rh, "poll", return_value={"state": "failed", "error": "expired"}) as poll, mock.patch.object(
            media, "last_frame", side_effect=subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Invalid data found")
        ) as extract, mock.patch.object(media, "duration", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(job, {}, {"idx": 0}, [])
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(job, {}, {"idx": 0}, [])
        poll.assert_called_once_with("paid")
        extract.assert_called_once()
        persisted = film.Job(self.out).state["segs"]["0"]
        self.assertTrue(persisted["terminal_failed"])
        self.assertEqual({name: persisted[name] for name in billing}, billing)
        self.assertFalse(clip.exists())

    def test_r5p2_comfy_drain_repolls_corrupt_clip_and_extracts_valid_clip_offline(self):
        url = "http://localhost:8188"
        settings = {"provider": "comfyui", "comfyui_url": url, "comfyui_urls": [url, "http://localhost:8189"],
                    "comfyui_api_key": "", "concurrency": 2}
        job = film.Job(self.out)
        clip = self.out / "clips/seg1.mp4"
        seg = {"idx": 0}

        def download(_, out):
            out.write_bytes(b"valid")

        def extract(source, tail):
            if source.read_bytes() != b"valid":
                raise subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Invalid data found")
            tail.write_bytes(b"tail")

        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                (self.out / "clips/seg1-last.jpg").unlink(missing_ok=True)
                clip.write_bytes(b"truncated" if corrupt else b"valid")
                job.put("segs", "0", task="paid", file=str(clip), phase="tail", cny=1.25,
                        provider="comfyui", comfyui_url=settings["comfyui_urls"][1])
                status = {"state": "done", "url": "offline", "cny": 1.25}
                with mock.patch.object(film.config, "video_settings", return_value=settings), mock.patch.object(
                    film.comfy, "poll", return_value=status
                ) as poll, mock.patch.object(film.comfy, "download", side_effect=download), mock.patch.object(
                    media, "last_frame", side_effect=extract
                ):
                    film.stage_generate(job, {}, [seg], {0: []}, "none", drain_only=True)
                if corrupt:
                    poll.assert_called_once_with("paid", base_url=settings["comfyui_urls"][1])
                else:
                    poll.assert_not_called()
                self.assertEqual((self.out / "clips/seg1-last.jpg").read_bytes(), b"tail")

    def test_r5p1_report_metric_requires_boolean_billing(self):
        for flag in ("false", 1, None):
            with self.subTest(flag=flag):
                self.assertIsNone(film._report_metric({"0": {"cny": 2, "billing_complete": flag}}, "cny"))

    def test_r5p1_single_clip_checks_pause_before_missing_reference(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("h3_cli", film.config.ROOT / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        args = SimpleNamespace(image=[str(self.out / "missing.jpg")])
        with mock.patch.object(control, "make_pause_checker", return_value=lambda: True):
            with self.assertRaises(control.JobPaused):
                cli._cmd_one_locked(args, self.out)

    def test_r5p1_published_frame_preserves_policy_error(self):
        target = self.out / "existing.png"
        target.write_bytes(b"pixels")
        with mock.patch.object(frames, "poll", side_effect=frames.ContentPolicyError("policy")):
            with self.assertRaises(frames.ContentPolicyError):
                frames.draw("prompt", [], "9:16", target, task="paid", published=True)
