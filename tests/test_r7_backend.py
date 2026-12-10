"""Offline regressions for the Run 6 Pass 3 blocking findings."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from h3ref import comfy, config, control, film, frames, media, rh
from scripts import prepare_downgrade
from workbench import inputs, jobs, segments, storyboard


class RunSevenBackendTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name).resolve()
        for name in ("inputs", "clips", "frames"):
            (self.out / name).mkdir()
        self.job = film.Job(self.out)
        self.clip = self.out / "clips/seg1.mp4"
        self.frame_edit = self.out / "inputs/frame-edit.json"
        self.segment_edit = self.out / "inputs/segment-edit.json"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"kind": "film", "output_dir": str(self.out), "operation": "pipeline",
                        "demo": False, "lang": "en", "frames": "none", "film": self.script}

    def runner(self, **fields):
        request = {**self.request, **fields}
        jobs.write_json(self.out / "inputs/request.json", request)
        jobs.write_json(self.out / "inputs/film.json", self.script)
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        record = {key: request[key] for key in ("kind", "demo", "lang", "operation", "output_dir")}
        record.update(id="job", status="paused", created_at="2026-12-06T00:00:00+0000")
        runner.records["job"] = record
        runner.save(record)
        return runner

    def failed_segment_edit(self):
        staged = film.Job(self.out / "inputs/segment-edit")
        staged.put("segs", "0", task="failed-edit", terminal_failed=True, cny=0.25)
        self.clip.write_bytes(b"original video")
        self.job.put("segs", "0", file=str(self.clip), cny=1)
        jobs.write_json(self.segment_edit, {"revision": "edit", "number": 1, "previous": self.job.state["segs"]["0"]})

    def one_cli(self):
        spec = importlib.util.spec_from_file_location("h3_cli_r7", Path(__file__).parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        return cli

    def test_01_one_keeps_previous_clip_out_of_unconfirmed_submission(self):
        cli = self.one_cli()
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"previous")
        jobs.write_json(self.job.file, {"h3": "prompt"})
        args = SimpleNamespace(image=[], seed=1, seconds=8, aspect="9:16")

        def submit(*_args, record_submission, **_kwargs):
            record_submission(True)
            raise RuntimeError("lost response")

        with mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}), \
             mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", side_effect=submit), \
             self.assertRaisesRegex(RuntimeError, "lost response"):
            cli._cmd_one_locked(args, self.out)
        self.assertFalse(clip.exists())
        self.assertEqual([p.read_bytes() for p in self.out.glob(".submit-*/clip.mp4")], [b"previous"])

    def test_01_one_poll_phase_cannot_adopt_unattributed_clip(self):
        (self.out / "clip.mp4").write_bytes(b"previous")
        jobs.write_json(self.job.file, {"phase": "poll", "task": "accepted", "media_task": "accepted"})
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", return_value=8), self.assertRaises(RuntimeError):
            self.one_cli()._cmd_one_locked(SimpleNamespace(image=[], check=False), self.out)

    def test_02_placeholder_poll_does_not_prevent_segment_download_recovery(self):
        self.clip.write_bytes(b"local download")
        self.job.put("segs", "0", task="paid", media_task="paid", phase="download", provider="runninghub")
        replies = [{"code": 999, "msg": "temporary"}, {"code": 805, "msg": "expired"}]
        with mock.patch.object(rh, "_post", side_effect=replies), mock.patch.object(film.time, "sleep"), \
             mock.patch.object(media, "duration", return_value=8), mock.patch.object(media, "last_frame"):
            recovered = film._generate_segment(self.job, self.script, {"idx": 0}, [])
        self.assertEqual(recovered["file"], str(self.clip))

    def test_02_comfy_missing_history_marks_only_placeholder_unconfirmed(self):
        with mock.patch.object(comfy, "_resolve_endpoint", return_value=("http://localhost:8188", "")), \
             mock.patch.object(comfy.http, "request", side_effect=[
                 {}, {"queue_running": [], "queue_pending": []},
                 {}, {"queue_running": [[1, "r7"]], "queue_pending": []},
             ]):
            self.assertIs(comfy.poll("r7").get("unconfirmed"), True)
            self.assertEqual(comfy.poll("r7"), {"state": "running", "queued": False})

    def test_03_segment_presubmit_save_failure_restores_memory_and_clip(self):
        self.clip.write_bytes(b"old clip")
        self.job.put("segs", "0", h3="prompt", file=None)
        save = self.job.save
        before = {}

        def fail_marker_save(**kwargs):
            if self.job.state["segs"]["0"].get("submission_unknown"):
                raise OSError("state disk full")
            save(**kwargs)

        def submit(*_args, record_submission, **_kwargs):
            before.update(self.job.state["segs"]["0"])
            record_submission(True)

        with mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}), \
             mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", side_effect=submit), \
             mock.patch.object(self.job, "save", side_effect=fail_marker_save), \
             self.assertRaisesRegex(OSError, "state disk full"):
            film._generate_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])
        self.assertEqual(self.job.state["segs"]["0"], before)
        self.assertTrue(self.clip.exists())
        self.assertEqual(list(self.clip.parent.glob(".submit-*")), [])

    def test_03_segment_keeps_backup_after_uncertain_response(self):
        self.clip.write_bytes(b"old clip")
        self.job.put("segs", "0", h3="prompt", file=None)

        def submit(*_args, record_submission, **_kwargs):
            record_submission(True)
            raise RuntimeError("lost response")

        with mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}), \
             mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", side_effect=submit), \
             self.assertRaisesRegex(RuntimeError, "lost response"):
            film._generate_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])
        self.assertEqual([p.read_bytes() for p in self.clip.parent.glob(".submit-*/seg1.mp4")], [b"old clip"])
        self.assertIs(film.Job(self.out).state["segs"]["0"]["prior_billing_complete"], False)

    def test_03_frame_presubmit_save_failure_does_not_stash_billing(self):
        self.job.put("frames", "s1-1", file="frames/s1-1.png", cny=1)
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}
        save = self.job.save
        failed = False

        def fail_marker_save(**kwargs):
            nonlocal failed
            if not failed and self.job.state["frames"]["s1-1"].get("submission_unknown"):
                failed = True
                raise OSError("state disk full")
            save(**kwargs)

        def draw(*_args, record, **_kwargs):
            record(submission_unknown=True)

        with mock.patch.object(frames, "draw", side_effect=draw), \
             mock.patch.object(self.job, "save", side_effect=fail_marker_save):
            self.assertEqual(film.stage_frames(self.job, self.script, planned, pictures, optimize_storyboard=False), ["s1-1"])
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertTrue(failed)
        self.assertFalse(saved.get("submission_unknown"))
        self.assertEqual(saved["cny"], 1)

    def test_04_redo_recovers_only_if_original_state_bytes_match(self):
        self.job.put("segs", "0", cny=1)
        original = self.job.file.read_bytes()
        token = hashlib.sha256(original).hexdigest()
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.job.file.write_bytes(original + (b"\n" if changed else b""))
                self.clip.unlink(missing_ok=True)
                backup = self.clip.parent / f".redo-{changed}"
                backup.mkdir()
                (backup / self.clip.name).write_bytes(b"saved video")
                (backup / ".pending").write_bytes(f"h3-redo-pending\n{token}\n".encode("ascii"))
                with film.hold_posix_worker_lock(self.out):
                    film.invalidate_segments(self.job, "shot", [])
                self.assertEqual(self.clip.exists(), not changed)
                self.assertEqual((backup / ".pending").exists(), changed)
                self.assertFalse((backup / ".committed").exists())

    def test_04_redo_writes_pending_marker_before_moving_media(self):
        self.clip.write_bytes(b"old clip")
        self.job.put("segs", "0", file=str(self.clip), cny=1)
        record_bytes = json.dumps({"0": {"file": str(self.clip), "cny": 1}},
                                  sort_keys=True, separators=(",", ":")).encode("ascii")
        token = hashlib.sha256(record_bytes).hexdigest()
        expected_after = film.invalidated_segment_records(self.job.state["segs"], "shot", [1], job_dir=self.out)
        after = film._redo_state_token({"segs": expected_after}, ["0"])
        move = control.move_regular_file

        def check_marker(source, destination):
            marker = destination.parent / ".pending"
            self.assertTrue(marker.is_file())
            self.assertEqual(json.loads(marker.read_text()), {"v": 2, "keys": ["0"], "before": token, "after": after})
            move(source, destination)

        with film.hold_posix_worker_lock(self.out), mock.patch.object(control, "move_regular_file", side_effect=check_marker):
            film.invalidate_segments(self.job, "shot", [1])
        self.assertFalse(self.clip.exists())
        self.assertEqual(list(self.clip.parent.glob(".redo-*")), [])

    def test_04_move_fallback_retries_sharing_conflict_and_rejects_directory_target(self):
        target = self.out / "clips/moved.mp4"
        self.clip.write_bytes(b"saved")
        target.mkdir()
        replace = os.replace
        attempts = []

        def replace_after_conflict(source, destination):
            attempts.append(destination)
            if len(attempts) == 1:
                error = PermissionError("sharing violation")
                error.winerror = 32
                raise error
            replace(source, destination)

        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), \
             mock.patch.object(os, "replace", side_effect=replace_after_conflict):
            with self.assertRaises(OSError):
                control.move_regular_file(self.clip, target)
            self.assertEqual(attempts, [])
            target.rmdir()
            control.move_regular_file(self.clip, target)
        self.assertEqual(target.read_bytes(), b"saved")

    def test_05_ffmpeg_retains_stderr_tail_when_disk_spooling_is_unavailable(self):
        popen = subprocess.Popen
        emitter = "import sys; sys.stderr.buffer.write(b'x' * 100000 + b'tail'); sys.exit(1)"

        def launch_emitter(_cmd, **options):
            return popen([sys.executable, "-c", emitter], **options)

        with mock.patch.object(tempfile, "TemporaryFile", side_effect=OSError("no spool space")), \
             mock.patch.object(media.subprocess, "Popen", side_effect=launch_emitter), \
             contextlib.redirect_stderr(io.StringIO()), self.assertRaises(subprocess.CalledProcessError) as raised:
            media.ff("input")
        self.assertEqual(raised.exception.stderr, b"x" * 65532 + b"tail")

    def test_05_empty_ffmpeg_diagnostics_do_not_prove_corruption(self):
        for stderr in (None, b" ", "  "):
            with self.subTest(stderr=stderr):
                self.assertFalse(film.is_corrupt_media_tail_error(subprocess.CalledProcessError(1, "ffmpeg", stderr=stderr)))

    def test_06_downgrade_blocks_untransferred_failed_frame_fee(self):
        self.job.save()
        jobs.write_json(self.frame_edit, {"key": "s1-1", "task": "paid", "task_failed": True,
                                         "revision": "draft", "cny": 0.25, "previous": {}})
        with self.assertRaisesRegex(ValueError, "frame-edit.json"):
            prepare_downgrade._inspect_film(self.out, {"demo": False})

    def test_06_legacy_batch_frame_failure_records_missing_file(self):
        self.job.put("frames", "s1-1", task="paid", prompt="Walk.")
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}
        with mock.patch.object(frames, "poll", return_value={"state": "failed", "cny": 0.25, "error": "denied"}):
            self.assertEqual(film.stage_frames(self.job, self.script, planned, pictures,
                                               resume_tasks=True, optimize_storyboard=False), ["s1-1"])
        saved = self.job.state["frames"]["s1-1"]
        self.assertEqual(saved["cny"], 0.25)
        self.assertIn("file", saved)
        self.assertIsNone(saved["file"])

    def test_07_cli_blocks_unpublished_png_and_untransferred_failure(self):
        pending = {"key": "s1-1", "revision": "draft", "task": "paid", "task_failed": True, "cny": 0.25}
        jobs.write_json(self.frame_edit, pending)
        self.assertEqual(film._workbench_activity_locked(self.out), self.frame_edit)
        self.job.put("frames", "s1-1", task_failed=True, billed_task="paid", cny=0.25)
        self.assertIsNone(film._workbench_activity_locked(self.out))
        (self.out / "inputs/frame-draft.png").write_bytes(b"pending image")
        self.assertEqual(film._workbench_activity_locked(self.out), self.frame_edit)

    def test_08_windows_retains_live_child_then_closes_old_lock_before_probe(self):
        runner = self.runner()
        record = runner.records["job"]
        handle = mock.Mock()
        child = mock.Mock(windows_job=None)
        child.poll.side_effect = [None, 0]
        runner._uncleaned_children["job"] = child
        runner._uncleaned_worker_locks["job"] = handle
        windows = SimpleNamespace(name="nt", getpid=os.getpid, path=os.path)
        with mock.patch.object(jobs, "os", windows), mock.patch.object(jobs, "probe_worker_lock",
                side_effect=lambda _: "held" if not handle.close.called else "unlocked"):
            self.assertEqual(runner._record_owns_live_process(record), (True, "job"))
            handle.close.assert_not_called()
            self.assertEqual(runner._record_owns_live_process(record), (False, None))
        handle.close.assert_called_once()

    def test_09_windows_lock_without_pid_blocks_recovery_and_stale_record_mutation(self):
        runner = self.runner()
        record = runner.records["job"]
        record.update(status="failed", cleanup_failed=True)
        runner.save(record)
        windows = SimpleNamespace(**{**vars(os), "name": "nt"})
        with mock.patch.object(jobs, "os", windows), mock.patch.object(jobs, "probe_worker_lock", return_value="held"):
            recovered = jobs.Jobs(self.out, runner.storage)
            self.addCleanup(recovered.close)
            self.assertTrue(recovered.records["job"].get("cleanup_failed"))
            self.assertEqual(runner._record_owns_live_process(record), (True, "job"))

    def test_10_replacing_same_frame_edit_accounts_for_failed_charge(self):
        runner = self.runner(operation="frame", frames="shot")
        self.job.put("frames", "s1-1", file="frames/s1-1.png", prior_cny=1.5)
        self.frame_edit.write_text(json.dumps({"key": "s1-1", "task_failed": True, "error": "denied",
                                              "task": "paid", "cny": 0.25, "revision": "draft"}))
        description = {"key": "s1-1", "path": self.out / "frames/s1-1.png", "segment": 1, "references": []}
        with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
             mock.patch.object(runner, "snapshot", return_value={}), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"):
            runner.edit_frame("job", "s1-1", "New prompt", {})
        pending = json.loads(self.frame_edit.read_text())
        self.assertEqual(pending["previous"].get("cny"), 1.75)
        self.assertEqual(pending["previous"]["billed_task"], "paid")
        self.assertFalse(film.has_prior_billing(pending["previous"]))

    def test_11_retrieve_frames_reconciles_failed_edit_before_discard(self):
        runner = self.runner(operation="frames", frames="shot")
        self.job.put("frames", "s1-1", task="active")
        jobs.write_json(self.frame_edit, {"key": "s1-2", "task": "paid-edit", "task_failed": True,
                                         "revision": "draft", "cny": 0.25})
        snapshot = {"storyboard": [{"key": "s1-1", "task_pending": True}], "segments": [], "review": {}}
        with mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"), \
             mock.patch.object(runner, "snapshot", return_value=snapshot):
            runner.resume("job", {}, intent="retrieve_only")
        self.assertFalse(self.frame_edit.exists())
        saved_frames = film.Job(self.out).state["frames"]
        self.assertEqual(saved_frames["s1-2"]["cny"], 0.25)
        self.assertEqual(saved_frames["s1-1"]["task"], "active")

    def test_12_assemble_reconciles_failed_segment_edit_before_restart(self):
        self.failed_segment_edit()
        with mock.patch.object(segments, "assembly_status", return_value={"ready": True, "version": "version"}):
            segments.prepare_assembly({**self.request, "operation": "assemble"}, "version")
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["cny"], 1.25)
        self.assertFalse(self.segment_edit.exists())

    def test_12_continue_transfers_failed_fee_without_removing_retained_edit(self):
        runner = self.runner()
        self.failed_segment_edit()
        snapshot = {"can_continue": True, "review": {"complete": True}}
        with mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"), \
             mock.patch.object(runner, "snapshot", return_value=snapshot):
            runner.continue_film("job", {})
        self.assertTrue(self.segment_edit.exists())
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["cny"], 1.25)
        segments.reconcile_pending_segment(self.out, keep_pending=True)
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["cny"], 1.25)

    def test_12_retrieve_only_pipeline_reconciles_failed_fee_before_restart(self):
        runner = self.runner()
        self.failed_segment_edit()
        self.job.put("segs", "1", task="paid-sibling", phase="poll")
        snapshot = {"storyboard": [], "segments": [{"task_pending": True}], "review": {"complete": True}}
        with mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"), \
             mock.patch.object(runner, "snapshot", return_value=snapshot):
            runner.resume("job", {}, intent="retrieve_only")
        self.assertFalse(self.segment_edit.exists())
        live = film.Job(self.out).state["segs"]
        self.assertEqual(live["0"]["cny"], 1.25)
        self.assertEqual(live["1"]["task"], "paid-sibling")

    def test_13_reset_does_not_invalidate_when_pending_edit_cannot_reconcile(self):
        self.failed_segment_edit()
        with mock.patch.object(segments, "reconcile_pending_segment", return_value=False), \
             mock.patch.object(film, "run"), self.assertRaises(RuntimeError):
            storyboard.run({**self.request, "redo": [1]})
        self.assertTrue(self.clip.exists())
        self.assertFalse((self.out / "inputs/request.json").exists())

    def test_14_single_clip_retrieve_requires_only_ffprobe(self):
        self.job.file.write_text('{"task":"accepted","provider":"runninghub"}')
        request = {**self.request, "kind": "one", "drain_only": True, "prompt": ""}
        with mock.patch("shutil.which", side_effect=lambda name: "/bin/ffprobe" if name == "ffprobe" else None):
            inputs.preflight(request, {"RUNNINGHUB_API_KEY": "fixture"})

    def test_01_bound_one_resume_preserves_none_phase_across_transient_poll_error(self):
        cli = self.one_cli()
        (self.out / "clip.mp4").write_bytes(b"downloaded-video")
        self.job.file.write_text(json.dumps({"task": "paid", "media_task": "paid", "provider": "runninghub", "h3": "walk"}))
        args = SimpleNamespace(prompt="p", image=[], seconds=8, aspect="9:16", seed=1, check=False)
        with mock.patch.object(cli.rh, "poll", side_effect=RuntimeError("transient timeout")), \
             mock.patch.object(cli.config, "SUBTITLE_CHECKS_ENABLED", False):
            with self.assertRaisesRegex(RuntimeError, "transient timeout"):
                cli._cmd_one_locked(args, self.out)
        self.assertNotIn("phase", json.loads(self.job.file.read_text()))
        with mock.patch.object(cli.rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(cli.media, "duration", return_value=8.0), \
             mock.patch.object(cli.config, "SUBTITLE_CHECKS_ENABLED", False):
            cli._cmd_one_locked(args, self.out)
        saved = json.loads(self.job.file.read_text())
        self.assertFalse(saved.get("terminal_failed"))
        self.assertIs(saved["billing_complete"], False)
