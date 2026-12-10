"""Backend regressions for interrupted generation, billing, and downgrade gates."""

import errno
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import comfy, config, control, film, frames, media, rh
from scripts import prepare_downgrade as downgrade
from workbench import inputs, jobs, segments, server, storyboard


class BackendRunSixPassOne(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.out = self.root / "output"
        for name in ("inputs", "clips", "frames"):
            (self.out / name).mkdir(parents=True)
        self.job = film.Job(self.out)
        self.clip = self.out / "clips/seg1.mp4"
        self.tail = self.out / "clips/seg1-last.jpg"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"kind": "film", "output_dir": str(self.out), "operation": "pipeline",
                        "demo": False, "lang": "en", "frames": "shot", "film": self.script,
                        "optimize_storyboard": False}

    def stage_edit(self, record, **pending):
        staged = film.Job(self.out / "inputs/segment-edit")
        (staged.dir / "clips").mkdir(parents=True, exist_ok=True)
        staged.put("segs", "0", **record)
        jobs.write_json(self.out / "inputs/segment-edit.json",
                        {"revision": "edit", "number": 1, "previous": {}, **pending})
        return staged

    def test_r6p1_failed_redo_move_preserves_paid_state(self):
        self.clip.write_bytes(b"clip")
        self.job.put("segs", "0", file=str(self.clip), task="paid", cny=1.25)
        saved = self.job.file.read_bytes()
        with mock.patch.object(control, "move_regular_file",
                               side_effect=PermissionError(errno.EACCES, "denied")):
            with self.assertRaises(PermissionError):
                film.invalidate_segments(self.job, "shot", [1])
        self.assertEqual(self.job.file.read_bytes(), saved)
        self.assertEqual(self.job.state["segs"]["0"]["task"], "paid")

    def test_r6p1_redo_accepts_legacy_clip_and_carries_billing(self):
        self.clip.write_bytes(b"clip")
        self.job.put("segs", "0", task="paid", cny=1.25, coins=2, run_s=3, h3="prompt")
        self.assertTrue(film.segment_download_complete(self.out, 0, self.job.state["segs"]["0"]))
        self.assertEqual(film.invalidate_segments(self.job, "shot", [1]), [])
        record = film.Job(self.out).state["segs"]["0"]
        self.assertEqual(record, {"file": None, "h3": "prompt", "cny": 1.25, "coins": 2,
                                  "run_s": 3, "billing_complete": True})
        self.assertFalse(film.video_download_recorded(record))
        self.assertFalse(self.clip.exists())

    def test_r6p1_redo_preserves_incomplete_legacy_billing(self):
        self.job.put("segs", "0", file=str(self.clip), cny=None, prior_coins=2)
        film.invalidate_segments(self.job, "shot", [1])
        record = film.Job(self.out).state["segs"]["0"]
        self.assertEqual(record["coins"], 2)
        self.assertIs(record["file"], None)
        self.assertIs(record["billing_complete"], False)
        self.assertFalse(film.has_prior_billing(record))

    def test_r6p1_legacy_billed_task_is_not_charged_twice(self):
        charged = {"cny": 1.25, "coins": 10, "run_s": 23}
        result = film._settled_billing({"task": "paid", **charged}, charged, "paid", resumed=True, segment=True)
        self.assertEqual(result, {**charged, "billed_task": "paid", "billing_complete": True})

    def test_r6p1_legacy_unbilled_partial_accepts_confirmed_cost(self):
        legacy = {"task": "paid", "file": str(self.clip), "cny": None}
        for record, complete in ((legacy, True), ({**legacy, "revision": "manual"}, False)):
            with self.subTest(complete=complete):
                result = film._settled_billing(record, {"cny": 1}, "paid", resumed=True, segment=True)
                self.assertEqual(result["cny"], 1)
                self.assertIs(result["billing_complete"], complete)

    def test_r6p1_tail_filesystem_errors_and_timeouts_never_repoll(self):
        self.clip.write_bytes(b"clip")
        self.job.put("segs", "0", task="paid", cny=1, file=str(self.clip), phase="tail", provider="runninghub")
        for error in (FileNotFoundError(errno.ENOENT, "source disappeared"),
                      PermissionError(errno.EACCES, "source unreadable"),
                      OSError(errno.EMFILE, "too many open files"),
                      subprocess.TimeoutExpired("ffmpeg", 1)):
            self.job.put("segs", "0", terminal_failed=False)
            with self.subTest(error=error), mock.patch.object(media, "last_frame", side_effect=error), mock.patch.object(
                rh, "poll", return_value={"state": "failed", "error": "expired"}
            ) as poll:
                with self.assertRaises(type(error)):
                    film._generate_segment(self.job, {}, {"idx": 0}, [])
                poll.assert_not_called()
                self.assertFalse(film.Job(self.out).state["segs"]["0"].get("terminal_failed"))

    def test_r6p1_expired_zero_duration_clip_does_not_replace_tail(self):
        self.clip.write_bytes(b"clip")
        self.tail.write_bytes(b"existing tail")
        self.job.put("segs", "0", task="paid", media_task="paid", provider="runninghub")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), mock.patch.object(
            media, "duration", return_value=0
        ), mock.patch.object(media, "last_frame") as extract:
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(self.job, {}, {"idx": 0}, [])
        extract.assert_not_called()
        self.assertFalse(self.tail.exists())

    def test_r6p1_presubmit_upload_failure_keeps_leftover_media(self):
        self.clip.write_bytes(b"clip")
        self.tail.write_bytes(b"tail")
        self.job.put("segs", "0", h3="prompt", provider="runninghub")
        with mock.patch.object(rh, "upload_many", create=True, side_effect=RuntimeError("upload failed")):
            with self.assertRaisesRegex(RuntimeError, "upload failed"):
                film._generate_segment(self.job, self.script, {"idx": 0}, [], reference_paths=[])
        self.assertTrue(self.clip.exists())
        self.assertTrue(self.tail.exists())

    def test_r6p1_submit_unknown_stashes_billing_and_rejection_restores_it(self):
        original = {"h3": "prompt", "provider": "runninghub", "cny": 1, "file": str(self.clip), "revision": "legacy"}
        self.job.put("segs", "0", **original)

        def reject(graph, log, record_submission):
            record_submission(True)
            saved = film.Job(self.out).state["segs"]["0"]
            self.assertEqual(saved.get("prior_cny"), 1)
            self.assertIsNone(saved["file"])
            record_submission(False)
            raise rh.SubmissionRejected("rejected")

        with mock.patch.object(rh, "upload_many", create=True, return_value=[]), mock.patch.object(rh, "graph"), mock.patch.object(
            rh, "submit_with_retry", side_effect=reject
        ):
            with self.assertRaises(rh.SubmissionRejected):
                film._generate_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual({key: saved[key] for key in original}, original)
        self.assertFalse(film.has_prior_billing(saved))
        self.assertIs(saved["submission_unknown"], False)

    def test_r6p1_confirmed_download_clears_unknown_flag(self):
        self.job.put("segs", "0", task="paid", submission_unknown=True, provider="runninghub")
        with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": 1, "url": "offline"}), mock.patch.object(
            film.http, "download", side_effect=lambda _, path: path.write_bytes(b"clip")
        ), mock.patch.object(media, "last_frame", side_effect=lambda _, path: path.write_bytes(b"tail")):
            completed = film._generate_segment(self.job, {}, {"idx": 0}, [])
        self.assertIs(completed["submission_unknown"], False)

    def test_r6p1_single_clip_download_without_cost_clears_unknown_and_marks_incomplete(self):
        spec = importlib.util.spec_from_file_location("run6_cli", Path(__file__).resolve().parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        jobs.write_json(self.job.file, {"task": "paid", "submission_unknown": True})
        with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": None, "url": "offline"}), mock.patch.object(
            cli.http, "download", side_effect=lambda _, path: path.write_bytes(b"clip")
        ), mock.patch.object(media, "duration", return_value=8), mock.patch.object(config, "SUBTITLE_CHECKS_ENABLED", False):
            cli._cmd_one_locked(SimpleNamespace(image=[], check=False), self.out)
        completed = storyboard.read_json(self.job.file, {})
        self.assertIs(completed["submission_unknown"], False)
        self.assertIs(completed["billing_complete"], False)

    def test_r6p1_config_rejection_never_leaves_submission_unknown(self):
        for backend, resolver, name, error in (
            (rh, config, "rh_key", config.MissingConfiguration("missing")),
            (comfy, comfy, "_resolve_endpoint", ValueError("invalid endpoint")),
        ):
            with self.subTest(backend=backend.__name__), mock.patch.object(resolver, name, side_effect=error), mock.patch.object(
                backend.http, "request"
            ) as request:
                flags = []
                with self.assertRaises(type(error)):
                    backend.submit_with_retry({}, lambda _: None, record_submission=flags.append)
                request.assert_not_called()
                self.assertFalse(flags and flags[-1])

    def test_r6p1_taskless_staged_media_locks_standalone_cli(self):
        self.stage_edit({"file": "staged.mp4", "phase": "tail"})
        self.assertEqual(film._workbench_activity_locked(self.out), self.out / "inputs/segment-edit.json")

    def test_r6p1_windows_child_names_reject_colon(self):
        with mock.patch.object(control, "os", SimpleNamespace(name="nt")), mock.patch.object(
            control, "Path", side_effect=AssertionError("invalid name reached filesystem")
        ):
            self.assertIsNone(control.safe_output_child(self.out, "child:stream"))
            self.assertIsNone(control.safe_inputs_child(self.out, "child:stream"))
            with self.assertRaises(OSError):
                control.open_safe_inputs_file(self.out, "child:stream")

    def test_r6p1_single_clip_downgrade_blocks_billed_invalid_output(self):
        jobs.write_json(self.job.file, {"task": "paid", "h3": "prompt", "cny": 1, "terminal_failed": True})
        (self.out / "clip.mp4").write_bytes(b"clip")
        with self.assertRaises(ValueError):
            downgrade._inspect_one(self.out, {})
        jobs.write_json(self.job.file, {"task": "paid", "h3": "prompt", "cny": 1})
        (self.out / "clip.mp4").write_bytes(b"")
        with self.assertRaises(ValueError):
            downgrade._inspect_one(self.out, {})

    def test_r6p1_downgrade_blocks_zero_byte_billed_segment(self):
        self.clip.touch()
        self.job.put("segs", "0", cny=1, file=str(self.clip))
        with self.assertRaises(ValueError):
            downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_r6p1_downgrade_wraps_unsafe_segment_stat(self):
        self.job.put("segs", "0", cny=1, phase="tail", terminal_failed=True)
        with mock.patch.object(control, "safe_child_exists", side_effect=PermissionError(errno.EACCES, "denied")), mock.patch.object(
            control, "open_safe_regular_file", side_effect=PermissionError(errno.EACCES, "denied")
        ):
            with self.assertRaises(ValueError):
                downgrade._check_downgrade_segment_tails(self.out, self.job.state["segs"], "state.json:segs")

    def test_r6p1_downgrade_checks_stale_frame_billing_without_revision(self):
        self.job.put("frames", "s1-1", cny=1)
        path = self.out / "inputs/frame-edit.json"
        for edit in ({"key": "s1-1", "cny": 2, "previous": {"cny": 0}},
                     {"key": "s1-1", "cny": 2, "previous": {"cny": True}},
                     {"key": "s1-1", "previous": []}, {"key": "s1-1"},
                     {"key": "s1-1", "task": "queued", "error": "timeout", "previous": {"cny": 0}}):
            with self.subTest(edit=edit):
                jobs.write_json(path, edit)
                with self.assertRaises(ValueError):
                    downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_r6p1_downgrade_blocks_accepted_edit_over_billed_segment(self):
        self.job.put("segs", "0", file=None, cny=1)
        self.stage_edit({"task": "paid", "h3": "prompt"})
        with self.assertRaises(ValueError):
            downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_r6p1_windows_standalone_and_downgrade_share_worker_lock(self):
        storage = self.root / "storage"
        (storage / "jobs").mkdir(parents=True)
        jobs.write_json(storage / "jobs/job.json", {"id": "job", "status": "paused", "kind": "film",
                        "output_dir": str(self.out), "has_unsettled_tasks": False, "state_unreadable": False})
        fake_msvcrt = SimpleNamespace(LK_NBLCK=123, locking=mock.Mock())
        windows_os = SimpleNamespace(**vars(os))
        windows_os.name = "nt"
        with mock.patch.object(film, "os", windows_os), mock.patch.object(downgrade, "os", windows_os), mock.patch.object(
            control, "msvcrt", fake_msvcrt, create=True
        ), mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}):
            with film.hold_posix_worker_lock(self.out) as path:
                self.assertEqual(path, self.out / "inputs/worker.lock")
                fake_msvcrt.locking.assert_called_once_with(mock.ANY, fake_msvcrt.LK_NBLCK, 1)
                fake_msvcrt.locking.side_effect = PermissionError(errno.EACCES, "lock is held")
                with self.assertRaises(RuntimeError):
                    with film.hold_posix_worker_lock(self.out):
                        self.fail("busy Windows lock admitted another writer")
                for dry_run in (False, True):
                    count, ids, blockers = downgrade.prepare_downgrade(storage, dry_run=dry_run)
                    self.assertEqual((count, ids), (0, []))
                    self.assertIn("worker.lock is still held", blockers[0])
            fake_msvcrt.locking.reset_mock(side_effect=True)
            self.assertEqual(downgrade.prepare_downgrade(storage), (1, ["job"], []))
            self.assertEqual(fake_msvcrt.locking.call_count, 2)

    def test_r6p1_terminal_batch_frame_clears_stashed_billing(self):
        for failure in (RuntimeError("generation failed"), frames.ContentPolicyError("moderated")):
            with self.subTest(failure=type(failure)):
                self.job.state["frames"]["s1-1"] = {"task": "paid", "prior_cny": 1,
                                                      "cny": 1, "prior_billing_complete": False}
                self.job.save()

                def draw(*args, record, **kwargs):
                    if not isinstance(failure, frames.ContentPolicyError):
                        record(task_failed=True, error=str(failure))
                    raise failure

                with mock.patch.object(frames, "draw", side_effect=draw):
                    film.stage_frames(self.job, self.script, film.plan(self.script["shots"]),
                                      {0: [{"kind": "frame", "shot": 0}]}, optimize_storyboard=False)
                saved = film.Job(self.out).state["frames"]["s1-1"]
                self.assertFalse(film.has_prior_billing(saved))
                self.assertEqual(saved["cny"], 1)
                self.assertIs(saved["billing_complete"], False)

    def test_r6p1_saved_frame_failure_clears_live_stashed_billing(self):
        self.job.put("frames", "s1-1", cny=1, prior_cny=1, prior_billing_complete=False)
        storyboard.save_frame_failure(self.request, {"key": "s1-1", "task": "paid", "prompt": "Walk"},
                                      "generation failed", None)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertFalse(film.has_prior_billing(saved))
        self.assertEqual(saved["cny"], 1)
        self.assertIs(saved["billing_complete"], False)

    def test_r6p1_manual_frame_publish_is_durable_and_clears_stale_prior(self):
        target = self.out / "frames/s1-1.png"
        target.write_bytes(b"previous frame without billing")
        pending_path = self.out / "inputs/frame-edit.json"
        jobs.write_json(pending_path, {"key": "s1-1", "revision": "frame", "downloaded": True,
                                       "cny": 1, "prompt": "Walk",
                                       "previous": {"prior_cny": 1, "prior_billing_complete": False}})
        (self.out / "inputs/frame-frame.png").write_bytes(b"replacement")
        self.job.put("frames", "s1-1", prior_cny=1, prior_billing_complete=False)
        save = film.Job.save
        writes = []

        def track_save(job, *, durable=False):
            writes.append((durable, storyboard.read_json(pending_path, {}).get("applied")))
            return save(job, durable=durable)

        with mock.patch.object(storyboard, "plan", return_value=(self.script, None, None, [
            {"key": "s1-1", "path": target, "segment": 1}
        ])), mock.patch.object(film.Job, "save", track_save):
            storyboard.regenerate(self.request)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertEqual(target.read_bytes(), b"replacement")
        self.assertEqual(writes, [(True, None)])
        self.assertIs(saved["billing_complete"], False)
        self.assertFalse(film.has_prior_billing(saved))

    def test_r6p1_unlock_frame_clears_stashed_billing(self):
        app = self.route_app()
        runner = app.extensions["jobs"]
        record = runner.records["job"]
        record.update(self.request)
        jobs.write_json(self.out / "inputs/request.json", self.request)
        jobs.write_json(self.out / "inputs/film.json", self.script)
        self.job.put("frames", "s1-1", cny=1, prior_cny=1, prior_billing_complete=False, submission_unknown=True)
        previous = self.job.state["frames"]["s1-1"]
        token = storyboard.frame_unlock_token("s1-1", state_record=previous, pending_record={})
        runner.unlock_frame("job", "s1-1", token)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertIs(saved["billing_complete"], False)
        self.assertFalse(film.has_prior_billing(saved))

    def test_r6p1_superseded_failed_edit_transfers_once_and_preserves_cli_record(self):
        self.job.put("segs", "0", task="cli", h3="new prompt", file=None, cny=2, prior_cny=2)
        self.stage_edit({"task": "staged", "terminal_failed": True, "cny": 0.25, "run_s": 9,
                         "billing_complete": False}, previous={"task": "older"})
        self.assertEqual(jobs._pending_edit_billing(self.out, self.job.state)[2:], (0.25, 9))
        for _ in range(2):
            self.assertTrue(segments.reconcile_pending_segment(self.out, defer_unlink=True))
            saved = film.Job(self.out).state["segs"]["0"]
            self.assertEqual((saved["task"], saved["h3"], saved["cny"], saved["prior_cny"]),
                             ("cli", "new prompt", 2.25, 2.25))
        self.assertTrue(segments.reconcile_pending_segment(self.out))
        self.assertNotIn("unapplied_edit", film.Job(self.out).state["segs"]["0"])

    def test_r6p1_continue_supersede_transfers_failed_edit_before_durable_unlink(self):
        self.clip.write_bytes(b"live")
        live = {"file": str(self.clip), "cny": 1.25, "task": "original"}
        self.job.put("segs", "0", **live)
        self.stage_edit({"terminal_failed": True, "file": "staged.mp4"}, previous=live)
        pending_path = self.out / "inputs/segment-edit.json"
        original_unlink = control.safe_unlink_child

        def unlink(parent, name, **kwargs):
            if parent / name == pending_path:
                saved = film.Job(self.out).state["segs"]["0"]
                self.assertIs(saved["billing_complete"], False)
            return original_unlink(parent, name, **kwargs)

        with mock.patch.object(control, "safe_unlink_child", side_effect=unlink):
            self.assertTrue(segments.reconcile_pending_segment(self.out, supersede=True))
        self.assertFalse(pending_path.exists())
        self.assertNotIn("unapplied_edit", film.Job(self.out).state["segs"]["0"])

    def test_r6p1_clipless_transfer_marker_survives_recovery_without_task(self):
        self.job.put("segs", "0", file=None, cny=1.5, unapplied_edit={"revision": "edit"})
        self.stage_edit({"terminal_failed": True, "cny": 0.25})
        for _ in range(2):
            segments.reconcile_pending_segment(self.out, keep_pending=True)
            record = film.Job(self.out).state["segs"]["0"]
            self.assertEqual(record["cny"], 1.5)
            self.assertEqual(record["unapplied_edit"]["revision"], "edit")

    def test_r6p1_prepare_regeneration_keeps_transferred_clipless_billing_unbuilt(self):
        self.job.put("segs", "0", h3="live")
        self.stage_edit({"terminal_failed": True, "cny": 1})
        replacement = {"revision": "replacement", "previous": {"h3": "live"}}
        with mock.patch.object(segments, "regeneration_plan", return_value=replacement):
            segments.prepare_regeneration(self.request, 1, None)
        record = film.Job(self.out).state["segs"]["0"]
        self.assertEqual(record["cny"], 1)
        self.assertIsNone(record["file"])
        self.assertFalse(film.video_download_recorded(record))

    def test_r6p1_terminal_billing_is_not_transferred_into_same_published_revision(self):
        live = {"revision": "edit", "file": "live.mp4", "cny": 1}
        staged = {"terminal_failed": True, "cny": 1}
        self.assertFalse(segments._transfer_failed_staged_billing(live, {"revision": "edit"}, staged))
        self.assertEqual(live["cny"], 1)

    def test_r6p1_staged_repoll_failure_drops_generated_marker(self):
        self.stage_edit({"task": "staged", "provider": "runninghub", "file": "staged.mp4", "cny": 1}, generated=True)
        request = {**self.request, "operation": "segment", "segment_revision": "edit"}
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                segments.regenerate(request)
        path = self.out / "inputs/segment-edit.json"
        pending = storyboard.read_json(path, {})
        self.assertFalse(pending.get("generated"))
        jobs.write_json(path, {**pending, "generated": True})
        staged, _ = segments._read_staged_segment(self.out, pending, "0")
        self.assertFalse(segments._staged_edit_requires_recovery({**pending, "generated": True}, staged, out=self.out))
        self.assertFalse(jobs._scan_unsettled_tasks(self.out, "film")[0])
        self.assertTrue(segments._staged_edit_requires_recovery({**pending, "publishing": True}, staged, out=self.out))

    def test_r6p1_staged_tail_timeout_does_not_repoll(self):
        staged = self.stage_edit({"task": "staged", "file": "staged.mp4", "cny": 1, "phase": "tail"})
        (staged.dir / "clips/seg1.mp4").write_bytes(b"clip")
        request = {**self.request, "operation": "segment", "segment_revision": "edit"}
        with mock.patch.object(media, "last_frame", side_effect=subprocess.TimeoutExpired("ffmpeg", 1)), mock.patch.object(
            film, "gen_segment", side_effect=AssertionError("repoll after timeout")
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                segments.regenerate(request)

    def test_r6p1_rewrite_resume_removes_transferred_staged_edit(self):
        self.job.put("segs", "0", revision="rewrite", zh="New prompt", h3="Rewritten",
                     cny=1.25, billed_edit_revision="edit", unapplied_edit={"revision": "edit", "prompt": "Old prompt"})
        self.stage_edit({"terminal_failed": True, "cny": 0.25, "task": "failed"})
        jobs.write_json(self.out / "inputs/prompt-rewrite.json", {"revision": "rewrite",
                        "mode": "single", "targets": [{"number": 1, "prompt": "New prompt"}]})
        segments._execute_rewrite_targets({**self.request, "segment_revision": "rewrite", "operation": "rewrite_segment"})
        self.assertFalse((self.out / "inputs/segment-edit.json").exists())
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertNotIn("unapplied_edit", saved)
        self.assertEqual(saved["cny"], 1.25)

    def test_r6p1_empty_clip_does_not_prevent_restoring_prompt_files(self):
        self.clip.touch()
        before = {"0": {"zh": "Walk", "h3": "Rewritten prompt"}}
        after = {"0": {**before["0"], "cny": 0.25}}
        segments._sync_reconciled_prompt_files(self.out, before, after)
        self.assertEqual((self.out / "prompts/seg1.zh.txt").read_text(encoding="utf-8"), "Walk")

    def test_r6p1_clip_replacement_marks_legacy_unbilled_media_incomplete(self):
        self.clip.write_bytes(b"unbilled video")
        version = segments.clip_version(self.clip, self.out)
        staged = self.stage_edit({"task": "paid", "file": "staged.mp4", "cny": 1},
                                 generated=True, version=version)
        (staged.dir / "clips/seg1.mp4").write_bytes(b"replacement")
        (staged.dir / "clips/seg1-last.jpg").write_bytes(b"tail")
        with mock.patch.object(media, "duration", return_value=8):
            segments.regenerate({**self.request, "operation": "segment", "segment_revision": "edit"})
        self.assertEqual(self.clip.read_bytes(), b"replacement")
        self.assertIs(film.Job(self.out).state["segs"]["0"]["billing_complete"], False)

    def test_r6p1_local_batch_frame_requires_apimart_for_partial_drain(self):
        self.job.put("frames", "s1-1", task="frame-paid")
        self.job.put("segs", "0", task="video-paid", provider="runninghub")
        png = self.out / "frames/s1-1.png"
        Image.new("RGB", (2, 2)).save(png)
        request = {**self.request, "drain_only": True}
        self.assertFalse(inputs.has_alternate_drain_work(request, ["runninghub"], {}))
        with mock.patch("shutil.which", return_value="ffmpeg"):
            with self.assertRaises(inputs.InputError):
                inputs.preflight(request, {})
            inputs.preflight(request, {"APIMART_API_KEY": "fixture"})

    def test_r6p1_unverified_group_created_after_leader_signal_is_not_signalled(self):
        # Only simulated liveness and signals are used on every host.
        fake_os = SimpleNamespace(name="posix", getpid=lambda: 2, getpgrp=lambda: 3, killpg=mock.Mock(), kill=mock.Mock())
        with mock.patch.object(jobs, "os", fake_os), mock.patch.object(
            jobs, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)
        ), mock.patch.object(
            jobs, "_pid_reused", return_value=False
        ), mock.patch.object(jobs, "_pid_identity_matches", return_value=True), mock.patch.object(
            jobs, "_posix_group_alive", side_effect=[False, True, True]
        ), mock.patch.object(jobs, "process_alive", side_effect=[True, False, False]), mock.patch.object(
            jobs, "_verify_posix_lock_group_ownership", return_value=False
        ), mock.patch.object(jobs, "_signal_posix_group") as kill_group, mock.patch.object(
            jobs.time, "monotonic", side_effect=[0, 3, 3, 7]
        ):
            with self.assertRaises(PermissionError):
                jobs._terminate_verified_orphan(4321, "identity")
        fake_os.kill.assert_called_once()
        kill_group.assert_not_called()

    def test_r6p1_open_folder_pinned_explorer_rejection_is_a_problem(self):
        app = self.route_app()
        failure = server._UnsafeExplorerPath("unsafe directory")
        with mock.patch.object(server, "_is_windows", return_value=True), mock.patch.object(
            server, "_open_windows_explorer", side_effect=failure
        ) as explorer:
            response = app.test_client().post("/api/jobs/job/open-folder", headers={"X-Workbench": "1", "Origin": "http://localhost"})
        explorer.assert_called_once_with(str(self.out))
        self.assertIs(type(failure), server._UnsafeExplorerPath)
        self.assertEqual((response.status_code, response.mimetype, response.json["code"]),
                         (400, "application/problem+json", "open_folder_unsafe_target"))

    def test_r6p1_delete_rejects_missing_header_and_foreign_origin(self):
        app = self.route_app()
        for headers in ({"Origin": "http://localhost"}, {"Origin": "https://example.invalid", "X-Workbench": "1"}):
            with self.subTest(headers=headers):
                response = app.test_client().delete("/api/jobs/job", headers=headers)
                self.assertEqual((response.status_code, response.mimetype, response.json["code"]),
                                 (400, "application/problem+json", "origin"))
                self.assertTrue((self.root / "storage/jobs/job.json").is_file())
                self.assertTrue(self.out.is_dir())

    def test_r6p1_post_wire_json_decode_error_keeps_submission_unknown(self):
        import json
        err = json.JSONDecodeError("truncated", "{", 1)
        for mod in (film.rh, film.comfy):
            seen = []
            with self.subTest(mod=mod.__name__), mock.patch.object(mod, "submit", side_effect=err):
                with self.assertRaises(json.JSONDecodeError):
                    mod.submit_with_retry({}, lambda *_: None, record_submission=seen.append)
            self.assertEqual(seen, [True])

    def route_app(self):
        app = server.create_app(storage=self.root / "storage", env_path=self.root / ".env")
        runner = app.extensions["jobs"]
        self.addCleanup(runner.close)
        record = {"id": "job", "kind": "film", "demo": False, "output_dir": str(self.out),
                  "status": "succeeded", "lang": "en", "operation": "pipeline",
                  "created_at": "2026-12-06T00:00:00+00:00"}
        runner.records["job"] = record
        runner.save(record)
        return app
