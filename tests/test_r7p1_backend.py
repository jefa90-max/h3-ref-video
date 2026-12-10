"""Run 7 Pass 1 offline regressions for paid output recovery."""

from contextlib import ExitStack
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import config, control, film, frames, http, media, rh
from scripts import prepare_downgrade as downgrade
from workbench import jobs, processes, segments, storyboard
from workbench.inputs import InputError


class RunSevenPassOneBackendTests(unittest.TestCase):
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
        self.request = {"kind": "film", "output_dir": str(self.out), "operation": "frames",
                        "demo": False, "lang": "en", "frames": "shot", "film": self.script}
        self.segment = {"idx": 0, "seconds": 8}
        self.args = SimpleNamespace(image=[], seed=1, seconds=8, aspect="9:16", check=False)

    def runner(self):
        jobs.write_json(self.out / "inputs/request.json", self.request)
        jobs.write_json(self.out / "inputs/film.json", self.script)
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        record = {key: self.request[key] for key in ("kind", "demo", "lang", "operation", "output_dir")}
        record.update(id="job", status="paused", created_at="2026-12-06T00:00:00+0000",
                      has_unsettled_tasks=False, state_unreadable=False)
        runner.records["job"] = record
        runner.save(record)
        return runner

    def one(self):
        spec = importlib.util.spec_from_file_location("h3_cli_r7p1", Path(__file__).parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        cli._cmd_one_locked(self.args, self.out)

    def generate(self):
        return film._generate_segment(self.job, self.script, self.segment, [], reference_paths=[])

    def mock_submit(self, stack, callback):
        stack.enter_context(mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}))
        stack.enter_context(mock.patch.object(rh, "graph"))
        stack.enter_context(mock.patch.object(rh, "submit_with_retry", side_effect=callback))

    def test_b01_single_endpoint_rejects_raw_delimiters_and_controls(self):
        for suffix in ("/one,two", "/one\u2028two", "/one\two", "/one\x7f", "/one\n"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                config.validate_endpoint_url("http://localhost:8188" + suffix, "endpoint")

    def test_b02_drain_config_import_survives_invalid_concurrency(self):
        for invalid in ("bad", "0", "-1"):
            with self.subTest(invalid=invalid):
                result = subprocess.run(
                    [sys.executable, "-c", "from h3ref import config; "
                     "assert config.RH_CONCURRENCY == 3; "
                     "assert config.video_settings(config.drain_video_env())['runninghub_concurrency'] == 3"],
                    env={**os.environ, "H3_SKIP_DOTENV": "1", "H3_DRAIN_ONLY": "1", "RUNNINGHUB_CONCURRENCY": invalid},
                    cwd=Path(__file__).parents[1],
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                with self.assertRaises(ValueError):
                    config.video_settings({"RUNNINGHUB_CONCURRENCY": invalid})

    def test_b03_segment_retains_backup_if_accepted_task_save_fails(self):
        self.clip.write_bytes(b"paid clip")
        self.job.put("segs", "0", h3="prompt")
        save = self.job.save

        def fail_accepted_save(**kwargs):
            if self.job.state["segs"]["0"].get("task"):
                raise OSError("disk full")
            save(**kwargs)

        def submit(*args, record_submission, **kwargs):
            record_submission(True)
            return "accepted"

        with ExitStack() as stack:
            self.mock_submit(stack, submit)
            stack.enter_context(mock.patch.object(self.job, "save", side_effect=fail_accepted_save))
            with self.assertRaisesRegex(OSError, "disk full"):
                self.generate()
        self.assertEqual([p.read_bytes() for p in self.clip.parent.glob(".submit-*/seg1.mp4")], [b"paid clip"])
        self.assertIs(film.Job(self.out).state["segs"]["0"]["submission_unknown"], True)

    def test_b03_one_retains_backup_after_replacement_fails(self):
        (self.out / "clip.mp4").write_bytes(b"paid clip")
        jobs.write_json(self.job.file, {"h3": "prompt"})
        with ExitStack() as stack:
            self.mock_submit(stack, lambda *args, **kwargs: "accepted")
            stack.enter_context(mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}))
            with self.assertRaises(RuntimeError):
                self.one()
        self.assertEqual([p.read_bytes() for p in self.out.glob(".submit-*/clip.mp4")], [b"paid clip"])
        self.assertEqual([p.read_bytes() for p in self.out.glob(".submit-*/.committed")], [b"h3-submit\n"])

    def test_b03_replacement_is_published_before_backup_is_retired(self):
        self.clip.write_bytes(b"paid clip")
        self.job.put("segs", "0", h3="prompt")

        def submit(*args, record_submission, **kwargs):
            record_submission(True)
            return "replacement"

        def download(url, target):
            self.assertEqual([p.read_bytes() for p in self.clip.parent.glob(".submit-*/seg1.mp4")], [b"paid clip"])
            saved = film.Job(self.out).state["segs"]["0"]
            self.assertEqual((saved["task"], saved["media_task"]), ("replacement", "replacement"))
            target.write_bytes(b"replacement clip")

        with ExitStack() as stack:
            self.mock_submit(stack, submit)
            stack.enter_context(mock.patch.object(rh, "poll", return_value={"state": "done", "url": "fixture", "cny": 1}))
            stack.enter_context(mock.patch.object(http, "download", side_effect=download))
            stack.enter_context(mock.patch.object(media, "duration", return_value=8))
            stack.enter_context(mock.patch.object(media, "last_frame", side_effect=lambda clip, tail: tail.write_bytes(b"tail")))
            self.generate()
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["file"], str(self.clip))
        self.assertEqual(list(self.clip.parent.glob(".submit-*")), [])
        self.assertEqual(self.clip.read_bytes(), b"replacement clip")

    def test_b03_queue_full_crash_backup_restored_before_redo(self):
        backup = self.clip.parent / ".submit-interrupted"
        backup.mkdir()
        (backup / ".pending").write_bytes(b"h3-submit-pending\n0\n")
        (backup / self.clip.name).write_bytes(b"paid clip")
        self.job.put("segs", "0", file=None, submission_unknown=False)
        with film.hold_posix_worker_lock(self.out):
            film.invalidate_segments(self.job, "shot", [])
        self.assertTrue(self.clip.exists())
        self.assertEqual(self.clip.read_bytes(), b"paid clip")
        self.assertFalse(backup.exists())

    def test_b04_corrupt_cdn_frame_keeps_verified_local_pixels(self):
        target = self.out / "frames/s1-1.png"
        Image.new("RGB", (1, 1), "green").save(target)
        original = target.read_bytes()
        with mock.patch.object(frames, "poll", return_value={"state": "done", "url": "fixture", "cny": 1}), \
             mock.patch.object(http, "download", side_effect=lambda url, path: path.write_bytes(b"truncated")):
            self.assertEqual(frames.draw("prompt", [], "9:16", target, task="paid", published=True), 1)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_b05_unattributed_legacy_download_is_never_adopted(self):
        self.clip.write_bytes(b"previous task")
        for phase in (None, "download"):
            with self.subTest(phase=phase):
                self.job.put("segs", "0", task="paid", phase=phase, terminal_failed=False)
                with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
                     mock.patch.object(media, "duration", return_value=8), mock.patch.object(media, "last_frame"):
                    with self.assertRaises(RuntimeError):
                        self.generate()
                self.assertIs(self.job.state["segs"]["0"]["terminal_failed"], True)
                self.assertEqual(self.clip.read_bytes(), b"previous task")

    def test_b05_one_does_not_adopt_unattributed_download(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"previous task")
        jobs.write_json(self.job.file, {"task": "paid", "phase": "download"})
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", return_value=8), self.assertRaises(RuntimeError):
            self.one()
        self.assertIs(json.loads(self.job.file.read_text())["terminal_failed"], True)
        self.assertEqual(clip.read_bytes(), b"previous task")

    def test_b05_bound_clip_keeps_unknown_phase_after_poll_error(self):
        self.clip.write_bytes(b"local download")
        self.job.put("segs", "0", task="paid", media_task="paid")
        with mock.patch.object(rh, "poll", side_effect=RuntimeError("temporary")), \
             self.assertRaisesRegex(RuntimeError, "temporary"):
            self.generate()
        self.assertNotIn("phase", film.Job(self.out).state["segs"]["0"])

    def test_b05_moderation_refuses_bound_local_media(self):
        self.clip.write_bytes(b"local download")
        self.job.put("segs", "0", task="paid", media_task="paid", phase="download")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "moderation_failed": True}), \
             mock.patch.object(media, "duration", return_value=8), mock.patch.object(media, "last_frame"):
            with self.assertRaises(RuntimeError):
                self.generate()
        self.assertIs(self.job.state["segs"]["0"]["terminal_failed"], True)

    def test_b06_unrelated_state_write_cannot_commit_redo_backup(self):
        self.job.put("segs", "0", cny=1, file=str(self.clip))
        self.clip.write_bytes(b"paid clip")
        interrupted_redo = """
import os
from pathlib import Path
import sys
from unittest import mock
from h3ref import control, film

out = Path(sys.argv[1])
move = control.move_regular_file

def crash_after_move(source, target):
    move(source, target)
    os._exit(17)

with film.hold_posix_worker_lock(out), mock.patch.object(control, "move_regular_file", side_effect=crash_after_move):
    film.invalidate_segments(film.Job(out), "shot", [1])
"""
        crashed = subprocess.run([sys.executable, "-c", interrupted_redo, str(self.out)],
                                 env={**os.environ, "H3_SKIP_DOTENV": "1"}, cwd=Path(__file__).parents[1])
        self.assertEqual(crashed.returncode, 17)
        self.job.put("frames", "s1-1", prompt="new frame")
        with film.hold_posix_worker_lock(self.out):
            film.invalidate_segments(self.job, "shot", [])
        self.assertTrue(self.clip.exists())
        self.assertEqual(self.clip.read_bytes(), b"paid clip")
        self.assertEqual(list(self.clip.parent.glob(".redo-*")), [])

    def test_b07_downgrade_blocks_stranded_media_backups(self):
        staged = self.out / "inputs/segment-edit/clips"
        staged.mkdir(parents=True)
        for media_dir, dirname, name, marker, inspect in (
            (self.out, ".submit-accepted", "clip.mp4", ".committed", downgrade._inspect_one),
            (self.clip.parent, ".redo-interrupted", self.clip.name, ".pending", downgrade._inspect_film),
            (staged, ".submit-interrupted", self.clip.name, ".pending", downgrade._inspect_film),
        ):
            with self.subTest(directory=media_dir):
                if media_dir == staged:
                    jobs.write_json(self.segment_edit, {"number": 1, "revision": "edit", "previous": {}})
                with tempfile.TemporaryDirectory(prefix=dirname, dir=media_dir) as directory:
                    backup = Path(directory)
                    (backup / marker).write_text("h3-submit\n")
                    (backup / name).write_bytes(b"paid clip")
                    with self.assertRaisesRegex(ValueError, dirname):
                        inspect(self.out, {"status": "succeeded"})

    def test_b08_record_directory_sync_precedes_request_restore(self):
        runner = self.runner()
        req_path = self.out / "inputs/request.json"
        jobs.write_json(req_path, dict(self.request, drain_only=True, _restore_operation="frame"))
        jobs.write_json(self.frame_edit, {"key": "s1-1", "revision": "draft", "previous": {}})
        events = []
        write_json = downgrade.write_json
        sync = control.fsync_directory

        def write(path, value):
            write_json(path, value)
            events.append(("write", path))

        def flush(path):
            sync(path)
            events.append(("sync", path))

        with mock.patch.object(downgrade, "write_json", side_effect=write), \
             mock.patch.object(control, "fsync_directory", side_effect=flush):
            count, _, blockers = downgrade.prepare_downgrade(runner.storage)
        self.assertEqual((count, blockers), (1, []))
        record_index = next(i for i, (event, path) in enumerate(events) if event == "write" and path != req_path)
        record_path = events[record_index][1]
        self.assertIn(("sync", record_path.parent), events[record_index + 1:events.index(("write", req_path))])
        self.assertIn(("sync", req_path.parent), events[events.index(("write", req_path)) + 1:])

    def test_b08_coverage_retry_finishes_half_applied_downgrade(self):
        runner = self.runner()
        record = runner.records["job"]
        record.update(operation="frame", status="interrupted")
        runner.save(record)
        req_path = self.out / "inputs/request.json"
        jobs.write_json(req_path, dict(self.request, drain_only=True, _restore_operation="frame"))
        jobs.write_json(self.frame_edit, {"key": "s1-1", "revision": "draft", "previous": {}})

        self.assertEqual(downgrade.prepare_downgrade(runner.storage), (1, ["job"], []))
        request = json.loads(req_path.read_text())
        self.assertEqual(request["operation"], "frame")
        self.assertNotIn("_restore_operation", request)
        self.assertNotIn("drain_only", request)

    def test_b09_one_preserves_prior_unpublished_billing_on_download(self):
        jobs.write_json(self.job.file, {"task": "paid", "phase": "poll", "file": None, "cny": 1.25,
                                        "run_s": 4, "billing_complete": False})
        status = {"state": "done", "url": "fixture", "cny": 0.5, "run_seconds": 2}
        with mock.patch.object(rh, "poll", return_value=status), \
             mock.patch.object(http, "download", side_effect=lambda url, path: path.write_bytes(b"video")), \
             mock.patch.object(media, "duration", return_value=8):
            self.one()
        saved = json.loads(self.job.file.read_text())
        self.assertEqual((saved["cny"], saved["run_s"], saved["billing_complete"]), (1.75, 6, False))

    def test_b09_one_replacement_keeps_unbilled_local_clip_incomplete(self):
        (self.out / "clip.mp4").write_bytes(b"unbilled clip")
        jobs.write_json(self.job.file, {"h3": "prompt", "file": None})

        def submit(*args, record_submission, **kwargs):
            record_submission(True)
            return "replacement"

        with ExitStack() as stack:
            self.mock_submit(stack, submit)
            stack.enter_context(mock.patch.object(rh, "poll", return_value={"state": "done", "url": "fixture", "cny": 1}))
            stack.enter_context(mock.patch.object(http, "download", side_effect=lambda _, target: target.write_bytes(b"video")))
            stack.enter_context(mock.patch.object(media, "duration", return_value=8))
            self.one()
        saved = json.loads(self.job.file.read_text())
        self.assertEqual((saved["cny"], saved["billing_complete"]), (1, False))
        self.assertEqual(list(self.out.glob(".submit-*")), [])

    def test_b09_one_redownload_retains_same_task_charge_when_poll_omits_billing(self):
        jobs.write_json(self.job.file, {"task": "paid", "file": str(self.out / "clip.mp4"), "cny": 1.25,
                                        "run_s": 4, "billing_complete": True})
        with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "fixture", "cny": None}), \
             mock.patch.object(http, "download", side_effect=lambda url, path: path.write_bytes(b"video")), \
             mock.patch.object(media, "duration", return_value=8):
            self.one()
        saved = json.loads(self.job.file.read_text())
        self.assertEqual((saved["cny"], saved["run_s"], saved["billing_complete"]), (1.25, 4, True))

    def test_b10_unreadable_completed_clip_cannot_trigger_poll(self):
        self.clip.mkdir()
        self.job.put("segs", "0", task="paid", cny=1)
        with mock.patch.object(rh, "poll", side_effect=AssertionError("polled unreadable clip")), \
             self.assertRaises(OSError):
            self.generate()

    def test_b10_invalid_revision_and_unsafe_staging_block_pipeline(self):
        with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}):
            jobs.write_json(self.frame_edit, {"key": "s1-1", "revision": ["invalid"]})
            self.assertEqual(film._workbench_activity_locked(self.out), self.frame_edit)
            jobs.write_json(self.frame_edit, {"key": "s1-1", "revision": "edit"})
            (self.out / "inputs/frame-edit.png").mkdir()
            self.assertEqual(film._workbench_activity_locked(self.out), self.frame_edit)
            self.frame_edit.unlink()
            jobs.write_json(self.segment_edit, {"number": 1, "revision": "edit"})
            (self.out / "inputs/segment-edit/clips/seg1.mp4").mkdir(parents=True)
            self.assertEqual(film._workbench_activity_locked(self.out), self.segment_edit)

    def test_b11_failed_frame_saves_clipless_taskless_billing_once(self):
        pending = {"key": "s1-1", "revision": "edit", "prompt": "Walk.",
                   "prior_cny": 0.25, "prior_billing_complete": False}
        for _ in range(2):
            storyboard.save_frame_failure(self.request, pending, "failed", None)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertIn("file", saved)
        self.assertIsNone(saved["file"])
        self.assertEqual(saved["cny"], 0.25)
        self.assertIs(saved["billing_complete"], False)

    def test_b11_unbilled_staged_frame_marks_failed_entry_incomplete(self):
        (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
        pending = {"key": "s1-1", "revision": "edit", "prompt": "Walk.", "task": "paid"}
        storyboard.save_frame_failure(self.request, pending, "failed", None)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertIs(saved.get("billing_complete"), False)

    def test_b12_charge_is_durable_before_cdn_download(self):
        jobs.write_json(self.frame_edit, {"key": "s1-1", "revision": "edit", "prompt": "Walk.", "task": "paid"})
        description = {"key": "s1-1", "path": self.out / "frames/s1-1.png", "reference_paths": []}
        status = {"state": "done", "url": "fixture", "cny": 0.42}

        def failing_download(url, path):
            self.assertEqual(json.loads(self.frame_edit.read_text()).get("cny"), 0.42)
            raise OSError("CDN unavailable")

        with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
             mock.patch.object(frames, "poll", return_value=status), \
             mock.patch.object(http, "download", side_effect=failing_download), \
             self.assertRaisesRegex(OSError, "CDN unavailable"):
            storyboard.regenerate(self.request)

    def test_b13_resume_rejects_invalid_key_and_unflushable_billing(self):
        runner = self.runner()
        self.job.put("frames", "s1-1", task="active")
        snapshot = {"storyboard": [{"key": "s1-1", "task_pending": True}], "segments": [], "review": {}}
        for pending in (
            {"key": ["broken"], "task_failed": True, "task": "paid-edit"},
            {"key": "s1-2", "cny": 0.5},
            {"key": "s1-2", "cny": 0.5, "task_failed": True},
        ):
            with self.subTest(pending=pending):
                runner.records["job"]["status"] = "paused"
                jobs.write_json(self.frame_edit, pending)
                with mock.patch.object(runner, "snapshot", return_value=snapshot), \
                     mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"), \
                     self.assertRaises(InputError):
                    runner.resume("job", {})
                self.assertEqual(json.loads(self.frame_edit.read_text()), pending)

    def test_b13_edit_rejects_invalid_key_and_unapplied_staged_png(self):
        self.request["operation"] = "frame"
        runner = self.runner()
        self.job.put("frames", "s1-1", error="failed")
        description = {"key": "s1-1", "path": self.out / "frames/s1-1.png", "segment": 1, "references": []}
        for pending in (
            {"key": "../state", "task_failed": True, "task": "paid-edit"},
            {"key": "s1-2", "revision": "edit"},
        ):
            with self.subTest(pending=pending):
                runner.records["job"]["status"] = "paused"
                jobs.write_json(self.frame_edit, pending)
                (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
                with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
                     mock.patch.object(runner, "snapshot", return_value={}), \
                     mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"), \
                     self.assertRaises(InputError):
                    runner.edit_frame("job", "s1-1", "New prompt", {})
                self.assertEqual(json.loads(self.frame_edit.read_text()), pending)

    def test_b13_moderation_billing_is_only_counted_once(self):
        jobs.write_json(self.frame_edit, {"key": "s1-1", "cny": 0.5, "moderation_error": "denied", "task": "paid"})
        state = {"frames": {"s1-1": {"billed_task": "paid", "cny": 0.5}}}
        self.assertEqual(jobs._pending_edit_billing(self.out, state)[1], 0)

    def test_b14_empty_png_does_not_hide_old_frame_error_on_edit(self):
        self.request["operation"] = "frame"
        runner = self.runner()
        self.job.put("frames", "s1-1", error="failed")
        (self.out / "frames/s1-2.png").touch()
        jobs.write_json(self.frame_edit, {"key": "s1-2", "revision": "edit", "error": "failed", "prompt": "Walk."})
        description = {"key": "s1-1", "path": self.out / "frames/s1-1.png", "segment": 1, "references": []}
        with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
             mock.patch.object(runner, "snapshot", return_value={}), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"):
            runner.edit_frame("job", "s1-1", "New prompt", {})
        self.assertEqual(film.Job(self.out).state["frames"].get("s1-2", {}).get("error"), "failed")

    def test_b14_unlock_empty_png_retains_error_for_manual_retry(self):
        runner = self.runner()
        (self.out / "frames/s1-1.png").touch()
        previous = {"submission_unknown": True, "submission_attempt": "attempt"}
        self.job.put("frames", "s1-1", **previous)
        token = storyboard.frame_unlock_token("s1-1", state_record=previous, pending_record={})
        with mock.patch.object(runner, "snapshot", return_value={}):
            runner.unlock_frame("job", "s1-1", token)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertFalse(saved["submission_unknown"])
        self.assertTrue(saved.get("error"))

    def test_b15_resume_cannot_restart_when_staged_png_prevents_discard(self):
        runner = self.runner()
        self.job.put("frames", "s1-1", task="active")
        jobs.write_json(self.frame_edit, {"key": "s1-2", "revision": "edit", "submission_unlocked": True})
        (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
        snapshot = {"storyboard": [{"key": "s1-1", "task_pending": True}], "segments": [], "review": {}}
        with mock.patch.object(runner, "snapshot", return_value=snapshot), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"), \
             self.assertRaises(InputError):
            runner.resume("job", {}, intent="retrieve_only")
        self.assertTrue(self.frame_edit.exists())

    def test_b15_retrieve_only_from_frame_op_blocks_unlocked_staged_png(self):
        self.request["operation"] = "frame"
        runner = self.runner()
        self.job.put("frames", "s1-1", task="active")
        jobs.write_json(self.frame_edit, {"key": "s1-2", "revision": "edit", "submission_unlocked": True})
        (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
        snapshot = {"storyboard": [{"key": "s1-1", "task_pending": True}], "segments": [], "review": {}}
        with mock.patch.object(runner, "snapshot", return_value=snapshot), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch") as launch, \
             self.assertRaises(InputError):
            runner.resume("job", {}, intent="retrieve_only")
        launch.assert_not_called()
        self.assertTrue(self.frame_edit.exists())

    def test_b16_windows_termination_requires_worker_lock_release(self):
        windows = SimpleNamespace(**{**vars(os), "name": "nt"})
        for state in ("held", "unreadable"):
            with self.subTest(state=state), mock.patch.object(jobs, "os", windows), \
                 mock.patch.object(processes, "windows_terminate_verified_pid"), \
                 mock.patch.object(jobs, "probe_worker_lock", return_value=state), \
                 self.assertRaises(TimeoutError):
                jobs._terminate_verified_orphan(123, {}, self.out)

    def test_b17_bad_state_keeps_pending_segment_and_live_state_intact(self):
        jobs.write_json(self.segment_edit, {"number": 1, "revision": "edit", "previous": {"h3": "old"}})
        oversized = json.dumps({"segs": {"0": {"task": "paid", "h3": "a" * 200}}}).encode()
        for raw in (b'{"segs":', b'{"segs":{"0":42}}', oversized):
            with self.subTest(size=len(raw)), mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 128):
                self.job.file.write_bytes(raw)
                self.assertFalse(segments.reconcile_pending_segment(self.out))
                self.assertTrue(self.segment_edit.exists())
                self.assertEqual(self.job.file.read_bytes(), raw)


