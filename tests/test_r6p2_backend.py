"""Regression tests for reconciliation, publication, and lock ownership."""

import contextlib
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from h3ref import config, control, film, frames, media, rh
from scripts import prepare_downgrade as downgrade
from workbench import jobs, segments, server, storyboard


class BackendRunSixPassTwo(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name).resolve()
        for name in ("inputs", "clips", "frames"):
            (self.out / name).mkdir()
        self.job = film.Job(self.out)
        self.clip = self.out / "clips/seg1.mp4"
        self.tail = self.out / "clips/seg1-last.jpg"
        self.edit = self.out / "inputs/segment-edit.json"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"kind": "film", "output_dir": str(self.out), "operation": "pipeline",
                        "demo": False, "lang": "en", "frames": "none", "film": self.script}

    def stage_edit(self, previous=None, **staged):
        job = film.Job(self.out / "inputs/segment-edit")
        (job.dir / "clips").mkdir(exist_ok=True)
        job.put("segs", "0", **staged)
        jobs.write_json(self.edit, {"revision": "edit", "number": 1, "previous": previous or {}})
        return job

    def live(self):
        return film.Job(self.out).state["segs"]["0"]

    def persist_request(self, runner, **fields):
        request = {**self.request, **fields}
        jobs.write_json(self.out / "inputs/request.json", request)
        jobs.write_json(self.out / "inputs/film.json", self.script)
        record = {k: request[k] for k in ("kind", "demo", "lang", "operation", "output_dir")}
        record.update(id="job", status="paused", created_at="2026-12-06T00:00:00+0000")
        runner.records["job"] = record
        runner.save(record)
        return request

    def test_clipless_cleanup_collapses_prior_billing(self):
        record = {"file": "legacy.mp4", "prior_cny": 0.5, "prior_coins": 2, "prior_run_s": -1,
                  "coins": 3, "prior_billing_complete": 0}
        segments._clear_clipless_attempt(record)
        self.assertEqual(record, {"file": None, "cny": 0.5, "coins": 3, "billing_complete": False})
        unbilled = {"file": "legacy.mp4", "cny": None}
        segments._clear_clipless_attempt(unbilled)
        self.assertEqual(unbilled, {"file": None, "cny": None, "billing_complete": False})

    def test_terminal_segment_failure_keeps_prior_billing(self):
        self.job.put("segs", "0", task="paid", file=None, phase="poll", prior_cny=0.5,
                     prior_coins=4, prior_run_s=10, prior_billing_complete=False)
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(self.job, self.script, {"idx": 0}, [])
        saved = self.live()
        self.assertEqual((saved["cny"], saved["coins"], saved["run_s"]), (0.5, 4, 10))
        self.assertIs(saved["billing_complete"], False)
        self.assertFalse(film.has_prior_billing(saved))

    def test_transfer_preserves_unresolved_task_and_adds_its_charge(self):
        live = {"task": "live", "phase": "poll"}
        segments._mark_failed_staged_billing(live, {"revision": "edit"},
                                            {"task": "old", "terminal_failed": True, "cny": 0.25})
        self.clip.write_bytes(b"partial")
        self.assertTrue(film._segment_task_unresolved(live, job_dir=self.out, clip_path="clips/seg1.mp4"))
        self.assertFalse(film.video_download_recorded(live))
        self.assertFalse(film.segment_download_complete(self.out, 0, live))
        settled = film._settled_billing(live, {"cny": 1.5, "coins": 60, "run_s": 300},
                                        "live", resumed=True, segment=True)
        self.assertEqual((settled["cny"], settled["coins"], settled["run_s"]), (1.75, 60, 300))

    def test_transfer_merges_prior_only_balance_and_incomplete_flag(self):
        live = {"file": None, "prior_cny": 0.5, "billing_complete": "invalid", "prior_billing_complete": True}
        segments._reconcile_failed_clipless_segment(
            live, {"revision": "edit"}, {"task": "old", "terminal_failed": True, "cny": 0.25})
        self.assertEqual(live["cny"], 0.75)
        self.assertIs(live["billing_complete"], False)
        self.assertFalse(film.has_prior_billing(live))

    def test_staged_media_without_billing_survives_reconciliation(self):
        self.job.put("segs", "0", phase="poll", task="live")
        staged = self.stage_edit(task="old", terminal_failed=True)
        (staged.dir / "clips/seg1.mp4").write_bytes(b"staged media")
        self.assertTrue(segments.reconcile_pending_segment(self.out))
        self.assertIs(self.live().get("billing_complete"), False)
        self.assertIsNone(self.live()["file"])

    def test_legacy_unbilled_media_survives_transfer_and_redo_as_incomplete(self):
        self.clip.write_bytes(b"old clip")
        self.job.put("segs", "0", h3="old prompt")
        film.invalidate_segments(self.job, "shot", [1])
        self.assertIs(self.live().get("billing_complete"), False)
        self.job.state["segs"]["0"] = {"h3": "old prompt"}
        self.job.save()
        self.clip.write_bytes(b"legacy clip")
        self.stage_edit(revision="staged", task="old", terminal_failed=True, cny=0.25)
        self.assertTrue(segments.reconcile_pending_segment(self.out))
        self.assertEqual(self.live()["cny"], 0.25)
        self.assertIs(self.live()["billing_complete"], False)

    def test_transferred_revision_survives_draft_replacement_and_invalidation(self):
        self.job.put("segs", "0", file=None, cny=1)
        self.stage_edit(task="staged", terminal_failed=True, cny=0.25)
        segments.reconcile_pending_segment(self.out, keep_pending=True)
        job = film.Job(self.out)
        job.put("segs", "0", unapplied_edit={"revision": "prompt-rewrite", "prompt": "New"})
        film.invalidate_segments(job, "shot", [1])
        self.assertEqual(jobs._pending_edit_billing(self.out, job.state)[2], 0)
        segments.reconcile_pending_segment(self.out, defer_unlink=True)
        self.assertEqual(self.live()["cny"], 1.25)

    def test_already_counted_superseded_edit_checks_sibling_billing(self):
        self.job.put("segs", "0", revision="edit", file=None, cny=1)
        staged = self.stage_edit({"revision": "old"}, cny=0.25)
        staged.put("segs", "1", run_s=-1)
        complete, _, staged_cny, _ = jobs._pending_edit_billing(self.out, self.job.state)
        self.assertFalse(complete)
        self.assertEqual(staged_cny, 0)

    def test_superseded_edit_reports_non_boolean_billing(self):
        self.job.put("segs", "0", revision="replacement")
        self.stage_edit(billing_complete="invalid")
        self.assertFalse(jobs._pending_edit_billing(self.out, self.job.state)[0])

    def test_cli_blocks_unreconciled_terminal_billing_but_allows_empty_failure(self):
        with mock.patch.object(film, "_IN_WORKBENCH_RUNNER", SimpleNamespace(active=False)), \
             mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}):
            self.stage_edit(terminal_failed=True, task="old")
            self.assertIsNone(film._workbench_activity_locked(self.out))
            for charge in ({"cny": 0}, {"prior_cny": 1}, {"billing_complete": 0}, {"coins": 1}):
                with self.subTest(charge=charge):
                    self.stage_edit(terminal_failed=True, task="old", **charge)
                    self.assertEqual(film._workbench_activity_locked(self.out), self.edit)

    def test_redo_reconciles_pending_segment_before_invalidation(self):
        self.job.put("segs", "0", h3="existing")
        self.stage_edit(task="old", terminal_failed=True, cny=0.25)
        with mock.patch.object(film, "run"):
            storyboard.run({**self.request, "redo": [1]})
        self.assertFalse(self.edit.exists())
        self.assertEqual(self.live()["cny"], 0.25)

    def test_pipeline_resume_commits_pending_billing_and_clears_applied_frame_edit(self):
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        self.persist_request(runner)
        review_version = runner.snapshot("job", include_logs=False)["review"]["version"]
        jobs.write_json(self.out / "inputs/review.json", {"confirmed_version": review_version})
        self.job.put("segs", "0", h3="existing", file=None)
        self.stage_edit({"revision": "superseded"}, task="old", terminal_failed=True, cny=0.25)
        frame_edit = self.out / "inputs/frame-edit.json"
        jobs.write_json(frame_edit, {"key": "s1-1", "revision": "frame", "applied": True})
        with mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"):
            runner.resume("job", {})
        self.assertFalse(self.edit.exists())
        self.assertFalse(frame_edit.exists())
        self.assertEqual(self.live()["cny"], 0.25)

    def test_prepare_single_rewrite_transfers_superseded_failed_billing(self):
        self.job.put("segs", "0", revision="live", h3="old prompt")
        self.stage_edit({"revision": "stale"}, task="old", terminal_failed=True, cny=0.25)
        card = segments.view(self.request, [], True)[0]
        segments.prepare_rewrite_segment(self.request, 1, prompt="Walk in a circle.", prompt_format="source",
                                         prompt_version=card["prompt_version"], defer_unlink=True)
        self.assertTrue(self.edit.exists())
        self.assertEqual(self.live()["cny"], 0.25)
        self.assertIsNone(self.live()["file"])
        self.assertEqual(self.live()["billed_edit_revision"], "edit")

    def test_execute_rewrite_transfers_billing_once_across_unlink_failure(self):
        self.clip.write_bytes(b"legacy unbilled")
        self.job.put("segs", "0", revision="live", h3="original")
        self.stage_edit({"revision": "stale"}, task="old", terminal_failed=True, cny=0.25)
        plan = self.out / "inputs/prompt-rewrite.json"
        jobs.write_json(plan, {"mode": "single", "revision": "rewrite", "errors": {}, "completed": [],
                               "targets": [{"number": 1, "prompt": "New", "previous": segments._rewrite_baseline(self.live())}]})
        request = {**self.request, "operation": "rewrite_segment", "segment_revision": "rewrite"}
        unlink = control.safe_unlink_child

        def fail_edit_unlink(parent, name, **kwargs):
            if parent / name == self.edit:
                raise OSError("unlink failed")
            unlink(parent, name, **kwargs)

        with mock.patch.object(film.rewrite, "rewrite", return_value="Rewritten"), \
             mock.patch.object(control, "safe_unlink_child", side_effect=fail_edit_unlink):
            with self.assertRaisesRegex(OSError, "unlink failed"):
                segments._execute_rewrite_targets(request)
        self.assertEqual(self.live()["cny"], 0.25)
        self.assertIs(self.live()["billing_complete"], False)
        film.Job(self.out).put("segs", "0", unapplied_edit={"revision": "other", "prompt": "Different draft"})
        with mock.patch.object(film.rewrite, "rewrite", side_effect=AssertionError("already rewritten")):
            segments._execute_rewrite_targets(request)
        self.assertFalse(self.edit.exists())
        self.assertEqual(self.live()["cny"], 0.25)

    def test_prompt_rewrite_archival_keeps_billing_marker_and_saves_durably(self):
        self.clip.write_bytes(b"live clip")
        self.job.put("segs", "0", revision="live", file=str(self.clip), cny=1)
        self.stage_edit(self.live(), task="old", terminal_failed=True, cny=0.25)
        segments.reconcile_pending_segment(self.out, defer_unlink=True)
        jobs.write_json(self.out / "inputs/prompt-rewrite.json", {
            "mode": "single", "revision": "rewrite", "completed": [],
            "targets": [{"number": 1, "prompt": "New", "previous": segments._rewrite_baseline(self.live())}],
        })
        save = film.Job.save
        writes = []

        def record_save(job, *, durable=False):
            writes.append(durable)
            save(job, durable=durable)

        with mock.patch.object(film.Job, "save", record_save):
            segments.reconcile_pending_prompt_rewrite(self.out, self.request, archive_single_except=0)
        self.assertEqual(writes, [True])
        self.assertEqual(self.live()["unapplied_edit"]["revision"], "rewrite")
        self.assertEqual(jobs._pending_edit_billing(self.out, film.Job(self.out).state)[2], 0)

    def paid_clip(self):
        self.clip.write_bytes(b"clip")
        self.tail.write_bytes(b"tail")
        self.job.put("segs", "0", file=str(self.clip), task="paid", cny=1)

    def test_redo_restores_state_after_replace_then_fsync_failure(self):
        self.paid_clip()
        sync = control.fsync_directory

        def sync_directory(path):
            if path == self.out:
                raise OSError(errno.EIO, "state directory sync")
            sync(path)

        with mock.patch.object(control, "fsync_directory", side_effect=sync_directory):
            with self.assertRaisesRegex(OSError, "state directory sync"):
                film.invalidate_segments(self.job, "shot", [1])
        self.assertEqual(self.live()["task"], "paid")
        self.assertEqual(self.clip.read_bytes(), b"clip")
        self.assertEqual(list(self.clip.parent.glob(".redo-*")), [])

    def test_redo_keeps_media_removed_when_state_restore_fails(self):
        self.paid_clip()
        original_state = self.job.file.read_bytes()
        sync = control.fsync_directory
        write_bytes = control.atomic_write_bytes_safe

        def sync_directory(path):
            if path == self.out:
                raise OSError(errno.EIO, "state directory sync")
            sync(path)

        def deny_state_restore(path, raw):
            if path == self.job.file and raw == original_state:
                raise OSError("restore denied")
            write_bytes(path, raw)

        with mock.patch.object(control, "fsync_directory", side_effect=sync_directory), \
             mock.patch.object(control, "atomic_write_bytes_safe", side_effect=deny_state_restore):
            with self.assertRaisesRegex(OSError, "state directory sync"):
                film.invalidate_segments(self.job, "shot", [1])
        self.assertEqual(self.live(), self.job.state["segs"]["0"])
        self.assertFalse(self.clip.exists())
        self.assertEqual([p.read_bytes() for p in self.clip.parent.glob(".redo-*/seg1.mp4")], [b"clip"])

    def test_redo_restores_after_second_move_or_save_failure(self):
        move = getattr(control, "move_regular_file", control.publish_staged_regular_file)

        def fail_second(source, destination):
            if source == self.tail:
                raise OSError("second move failed")
            move(source, destination)

        for failure_point in ("move", "save"):
            self.paid_clip()
            failure = (mock.patch.object(control, "move_regular_file", side_effect=fail_second, create=True)
                       if failure_point == "move" else mock.patch.object(self.job, "save", side_effect=OSError("save failed")))
            with self.subTest(failure_point=failure_point), failure, self.assertRaisesRegex(OSError, f"{failure_point} failed"):
                film.invalidate_segments(self.job, "shot", [1])
            self.assertEqual(self.live()["task"], "paid")
            self.assertEqual(self.clip.read_bytes(), b"clip")
            self.assertEqual(self.tail.read_bytes(), b"tail")
            self.assertEqual(list(self.clip.parent.glob(".redo-*")), [])

    def test_redo_retains_backup_when_media_restore_fails(self):
        self.paid_clip()
        move = getattr(control, "move_regular_file", control.publish_staged_regular_file)

        def restore_denied(source, target):
            if target == self.clip:
                raise OSError("clip restore failed")
            move(source, target)

        with mock.patch.object(control, "move_regular_file" if hasattr(control, "move_regular_file")
                               else "publish_staged_regular_file", side_effect=restore_denied), \
             mock.patch.object(self.job, "save", side_effect=OSError("state save failed")):
            with self.assertRaisesRegex(OSError, "state save failed"):
                film.invalidate_segments(self.job, "shot", [1])
        self.assertEqual(self.live()["task"], "paid")
        self.assertEqual([p.read_bytes() for p in self.clip.parent.glob(".redo-*/seg1.mp4")], [b"clip"])

    def test_redo_removes_only_expired_committed_backups(self):
        backups = {}
        for name, signature in (("safe", b"h3-redo\n"), ("untrusted", b"wrong"), ("uncommitted", None)):
            backup = self.clip.parent / f".redo-{name}"
            backup.mkdir()
            backups[name] = backup
            (backup / self.clip.name).write_bytes(b"backup")
            marker = backup / ".committed"
            if signature is not None:
                marker.write_bytes(signature)
                past = time.time() - 90000
                os.utime(marker, (past, past))
        film.invalidate_segments(self.job, "shot", [])
        self.assertFalse(backups["safe"].exists())
        self.assertTrue(backups["untrusted"].exists())
        self.assertTrue(backups["uncommitted"].exists())

    def test_downgrade_rejects_clipless_cost_but_allows_legacy_omission(self):
        for key in ("cny", "coins", "run_s"):
            with self.subTest(key=key):
                downgrade._check_record_billing({key: 0}, "state.json")
                with self.assertRaises(ValueError):
                    downgrade._check_record_billing({"file": None, key: 0}, "state.json")
        downgrade._check_record_billing({"file": None, "cny": None}, "state.json")

    def test_downgrade_validates_previous_segment_before_conversion(self):
        self.stage_edit()
        for previous in ([], {"billing_complete": False}, {"cny": -1}, {"file": "clip.mp4"}, {"file": None}):
            with self.subTest(previous=previous):
                jobs.write_json(self.edit, {"number": 1, "revision": "edit", "previous": previous})
                if previous == {"file": None}:
                    downgrade._inspect_film(self.out, {"status": "succeeded"})
                else:
                    with self.assertRaises(ValueError):
                        downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_downgrade_windows_lock_refuses_missing_inputs_and_allows_read_only_archive(self):
        windows = SimpleNamespace(name="nt", environ=os.environ)
        with mock.patch.object(downgrade, "os", windows), mock.patch.object(
            control, "acquire_windows_worker_lock", side_effect=PermissionError(errno.EROFS, "read-only")
        ) as acquire:
            with self.assertRaises(FileNotFoundError):
                downgrade._acquire_downgrade_lock(self.out / "missing", restore_request=False)
            acquire.assert_not_called()
            self.assertIsNone(downgrade._acquire_downgrade_lock(self.out, restore_request=False))
            with self.assertRaises(PermissionError):
                downgrade._acquire_downgrade_lock(self.out, restore_request=True)

    def test_first_done_poll_fetches_new_frame_and_falls_back_on_expiry(self):
        target = self.out / "frames/s1-1.png"
        from PIL import Image

        Image.new("RGB", (1, 1), "red").save(target)
        replacement = self.out / "replacement.png"
        Image.new("RGB", (1, 1), "green").save(replacement)
        new_bytes = replacement.read_bytes()
        with mock.patch.object(frames, "poll", return_value={"state": "done", "url": "new", "cny": 1}), \
             mock.patch.object(frames.http, "download", side_effect=lambda _, path: path.write_bytes(new_bytes)):
            self.assertEqual(frames.draw("prompt", [], "9:16", target, task="paid", published=True), 1)
        self.assertEqual(target.read_bytes(), new_bytes)
        with mock.patch.object(frames, "poll", return_value={"state": "done", "url": "new", "cny": 1}), \
             mock.patch.object(frames.http, "download", side_effect=OSError("expired")):
            self.assertEqual(frames.draw("prompt", [], "9:16", target, task="paid", published=True), 1)
        self.assertEqual(target.read_bytes(), new_bytes)

    def test_frame_presubmit_rollback_distinguishes_value_and_json_errors(self):
        for error, rollback in ((ValueError("preflight"), True), (config.MissingConfiguration("APIMart"), True),
                                (json.JSONDecodeError("response", "", 0), False)):
            def submit(*_args, before_submit, **_kwargs):
                before_submit()
                raise error

            record = mock.Mock()
            with self.subTest(error=error), mock.patch.object(frames, "submit", side_effect=submit):
                with self.assertRaises(type(error)):
                    frames.draw("prompt", [], "9:16", self.out / "frame.png", record=record)
                self.assertEqual(record.call_args.kwargs["submission_unknown"], not rollback)

    def test_frame_batch_saves_failed_fee_once_and_rejects_empty_frame(self):
        target = self.out / "frames/s1-1.png"
        target.touch()
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}

        def submit(*_args, before_submit, **_kwargs):
            before_submit()
            self.assertIsNone(film.Job(self.out).state["frames"]["s1-1"]["file"])
            return "paid"

        with mock.patch.object(frames, "submit", side_effect=submit), mock.patch.object(
            frames, "poll", return_value={"state": "failed", "cny": 0.25, "error": "rejected"}
        ):
            failures = film.stage_frames(self.job, self.script, planned, pictures, optimize_storyboard=False)
        self.assertEqual(failures, ["s1-1"])
        record = self.job.state["frames"]["s1-1"]
        self.assertEqual((record["task"], record["cny"]), ("paid", 0.25))

    def test_manual_frame_failure_accounts_for_confirmed_charge_once(self):
        target = self.out / "frames/s1-1.png"
        pending = {"key": "s1-1", "revision": "a" * 32, "prompt": "Revised", "task": "new",
                   "previous": {"prior_cny": 1, "prior_billing_complete": False}}
        jobs.write_json(self.out / "inputs/frame-edit.json", pending)
        self.job.put("frames", "s1-1", prior_cny=1, prior_billing_complete=False)
        with mock.patch.object(storyboard, "plan", return_value=(self.script, None, None, [
            {"key": "s1-1", "path": target, "segment": 1},
        ])), mock.patch.object(frames, "poll", return_value={"state": "failed", "error": "rejected", "cny": 0.25}):
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                storyboard.regenerate(self.request)
        saved = film.Job(self.out).state
        self.assertEqual(saved["frames"]["s1-1"]["cny"], 1.25)
        settled_pending = json.loads((self.out / "inputs/frame-edit.json").read_text())
        storyboard.save_frame_failure(self.request, settled_pending, "rejected", None)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["cny"], 1.25)
        self.assertEqual(jobs._pending_edit_billing(self.out, saved)[1], 0)

    def test_segment_rejects_old_clip_rescue_after_running_poll(self):
        self.clip.write_bytes(b"old")
        self.job.put("segs", "0", file=None, phase="download", task="paid", media_task="paid", provider="runninghub")
        statuses = [{"state": "running"}, {"state": "failed", "error": "expired"}]
        with mock.patch.object(rh, "poll", side_effect=statuses), mock.patch.object(film.time, "sleep"), \
             mock.patch.object(media, "duration", return_value=4), mock.patch.object(media, "last_frame"):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(self.job, self.script, {"idx": 0}, [])
        self.assertTrue(self.live()["terminal_failed"])

    def test_one_rescues_valid_download_only_before_running(self):
        spec = importlib.util.spec_from_file_location("h3_cli_r6p2", Path(__file__).parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        (self.out / "clip.mp4").write_bytes(b"local")
        state = self.out / "state.json"
        expired = {"state": "failed", "error": "expired"}
        for statuses, rescue in (([expired], True), ([{"state": "running"}, expired], False),
                                 ([{**expired, "moderation_failed": True}], False)):
            jobs.write_json(state, {"task": "paid", "media_task": "paid", "file": None, "cny": 0.25})
            with self.subTest(statuses=statuses), mock.patch.object(rh, "poll", side_effect=statuses), \
                 mock.patch.object(media, "duration", return_value=4), mock.patch.object(cli.time, "sleep"):
                if rescue:
                    cli._cmd_one_locked(SimpleNamespace(image=[]), self.out)
                    saved = json.loads(state.read_text())
                    self.assertFalse(saved.get("terminal_failed"))
                    self.assertIs(saved["billing_complete"], False)
                    self.assertEqual(saved["cny"], 0.25)
                else:
                    with self.assertRaises(RuntimeError):
                        cli._cmd_one_locked(SimpleNamespace(image=[]), self.out)

    def test_segment_presubmit_and_rejection_restore_clip_and_file_field(self):
        for error, explicit in ((ValueError("preflight"), False), (rh.SubmissionRejected("denied"), True)):
            self.clip.write_bytes(b"old clip")
            self.tail.write_bytes(b"old tail")
            self.job.state["segs"]["0"] = {"h3": "prompt", "provider": "runninghub", **({"file": None} if explicit else {})}
            self.job.save()

            def submit(*_args, record_submission, **_kwargs):
                self.assertFalse(self.clip.exists())
                record_submission(True)
                self.assertIsNone(self.live()["file"])
                record_submission(False)
                raise error

            with self.subTest(error=error), mock.patch.object(rh, "graph"), \
                 mock.patch.object(rh, "submit_with_retry", side_effect=submit):
                with self.assertRaises(type(error)):
                    film._generate_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])
            self.assertEqual(self.clip.read_bytes(), b"old clip")
            self.assertEqual(self.tail.read_bytes(), b"old tail")
            self.assertEqual("file" in self.live(), explicit)

    def test_new_segment_records_explicit_file_before_polling(self):
        self.job.put("segs", "0", h3="prompt", provider="runninghub")

        def poll(task):
            saved = self.live()
            self.assertEqual(saved["task"], task)
            self.assertIsNone(saved["file"])
            return {"state": "failed", "error": "unavailable"}

        with mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", return_value="paid"), \
             mock.patch.object(rh, "poll", side_effect=poll), self.assertRaisesRegex(RuntimeError, "unavailable"):
            film._generate_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])

    def test_control_idempotent_snapshots_release_global_lock(self):
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        record = {"id": "job", "status": "pausing", "operation_id": "op"}
        runner.records["job"] = record

        def snapshot(_identifier, saved):
            self.assertFalse(runner.lock._is_owned())
            return saved

        with mock.patch.object(runner, "_safe_control_snapshot", side_effect=snapshot):
            self.assertEqual(runner.pause("job", operation_id="op")["status"], "pausing")
            record["status"] = "stopped"
            self.assertEqual(runner.stop("job", operation_id="op")[0], 200)

    def test_frame_reference_route_rejects_invalid_character_paths(self):
        app = server.create_app(self.out / "storage", self.out / "unused.env")
        runner = app.extensions["jobs"]
        self.addCleanup(runner.close)
        self.persist_request(runner, operation="frames", frames="shot")
        with mock.patch.object(storyboard, "load_film_safe", return_value=self.script):
            for characters, status in ((7, 400), ("invalid", 400), ([1], 400), (None, 404), ([], 404)):
                with self.subTest(characters=characters):
                    self.job.put("frames", "s1-1", character_reference_paths=characters)
                    response = app.test_client().get("/api/jobs/job/frames/s1-1/references/0",
                                                     headers={"X-Workbench": "1"})
                    self.assertEqual(response.status_code, status)

    def test_ffmpeg_retains_only_stderr_tail(self):
        child = mock.Mock(stderr=io.BytesIO(b"x" * 100000 + b"tail"))
        child.wait.return_value = 1
        child.poll.return_value = 1
        output = io.StringIO()
        with mock.patch.object(media.subprocess, "Popen", return_value=child), contextlib.redirect_stderr(output):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                media.ff("input")
        self.assertEqual(len(raised.exception.stderr), 65536)
        self.assertTrue(output.getvalue().endswith("tail"))

    def test_ffmpeg_timeout_kills_child_and_preserves_drained_stderr_tail(self):
        stderr = io.BytesIO(b"x" * 100000 + b"timeout diagnostic")
        child = mock.Mock(stderr=stderr)
        readers = []

        def make_reader(*args, **kwargs):
            reader = thread_type(*args, **kwargs)
            readers.append(reader)
            return reader

        def wait(timeout=None):
            if timeout is not None:
                self.assertTrue(drained.wait(timeout=2))
                raise subprocess.TimeoutExpired("ffmpeg", timeout)
            return -9

        drained = threading.Event()
        read = stderr.read

        def read_stderr(size):
            chunk = read(size)
            if chunk:
                drained.set()
            return chunk

        thread_type = threading.Thread
        child.wait.side_effect = wait
        with mock.patch.object(media.subprocess, "Popen", return_value=child), \
             mock.patch.object(media.threading, "Thread", side_effect=make_reader), \
             mock.patch.object(stderr, "read", side_effect=read_stderr):
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                media.ff("input")
        self.assertEqual(child.method_calls, [mock.call.wait(timeout=900), mock.call.kill(), mock.call.wait()])
        self.assertEqual(raised.exception.timeout, 900)
        self.assertEqual(raised.exception.stderr, (b"x" * 100000 + b"timeout diagnostic")[-65536:])
        self.assertTrue(stderr.closed)
        self.assertEqual(len(readers), 1)
        self.assertFalse(readers[0].is_alive())

    def test_duration_distinguishes_corrupt_media_from_environmental_errors(self):
        for detail in ("Invalid data found", "Invalid data found when processing input",
                       "moov atom not found", "End of file"):
            with self.subTest(detail=detail), mock.patch.object(
                media.subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["ffprobe"], 1, stdout="", stderr=f"clip.mp4: {detail}\n",
                ),
            ):
                self.assertEqual(media.duration(self.clip), 0.0)
        with mock.patch.object(media.subprocess, "run", return_value=subprocess.CompletedProcess(
            ["ffprobe"], 1, stdout="", stderr="clip.mp4: Permission denied",
        )):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                media.duration(self.clip)
        self.assertIn("Permission denied", raised.exception.stderr)

    # Value: protects=media.duration require_video=True enforces non-attached V:0 video stream and propagates environmental ffprobe errors; fails_when=require_video guard drops V:0 check, accepts audio-only/corrupt containers, or swallows environmental ffprobe failures; why_new=existing media.duration tests only pass require_video=False and all caller tests mock media.duration; seam=none; no_claim=real ffprobe container decoding (mocked media.subprocess.run; unit only)
    def test_duration_require_video_enforces_video_stream_and_propagates_env_error(self):
        with mock.patch.object(media.subprocess, "run", side_effect=[
            subprocess.CompletedProcess(["ffprobe"], 0, stdout=""),
            subprocess.CompletedProcess(["ffprobe"], 0, stdout="8"),
        ]) as probe:
            self.assertEqual(media.duration(self.clip, require_video=True), 0.0)
        self.assertEqual(probe.call_count, 1)
        cmd = probe.call_args_list[0].args[0]
        self.assertEqual(cmd[cmd.index("-select_streams") + 1], "V:0")

        with mock.patch.object(media.subprocess, "run", side_effect=[
            subprocess.CompletedProcess(["ffprobe"], 0, stdout="0\n"),
            subprocess.CompletedProcess(["ffprobe"], 0, stdout="8.5\n"),
        ]) as probe:
            self.assertEqual(media.duration(self.clip, require_video=True), 8.5)
        self.assertEqual(probe.call_count, 2)
        cmd = probe.call_args_list[0].args[0]
        self.assertEqual(cmd[cmd.index("-select_streams") + 1], "V:0")

        with mock.patch.object(media.subprocess, "run", return_value=subprocess.CompletedProcess(
            ["ffprobe"], 1, stdout="", stderr="clip.mp4: moov atom not found\n",
        )) as probe:
            self.assertEqual(media.duration(self.clip, require_video=True), 0.0)
        self.assertEqual(probe.call_count, 1)

        with mock.patch.object(media.subprocess, "run", return_value=subprocess.CompletedProcess(
            ["ffprobe"], 1, stdout="", stderr="clip.mp4: Permission denied",
        )):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                media.duration(self.clip, require_video=True)
        self.assertIn("Permission denied", raised.exception.stderr)

    def test_media_writes_refuse_symlinked_parent_directories(self):
        target = self.out / "outside"
        target.mkdir()
        video = self.out / "video.mp4"
        video.write_bytes(b"video")
        for dirname in ("frames", "clips"):
            link = self.out / "symlink-job" / dirname
            link.parent.mkdir(exist_ok=True)
            try:
                link.symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"Cannot create directory symlink: {exc}")
        with mock.patch.object(frames, "poll", return_value={"state": "done", "url": "https://example.test/frame"}), \
             mock.patch.object(frames.http, "download") as download:
            with self.assertRaisesRegex(OSError, "Unsafe frame directory"):
                frames.draw("prompt", [], "9:16", self.out / "symlink-job/frames/frame.png",
                            task="accepted", published=True)
            download.assert_not_called()
        with mock.patch.object(media, "ff") as ffmpeg:
            with self.assertRaisesRegex(OSError, "Refusing unsafe output directory"):
                media.last_frame(video, self.out / "symlink-job/clips/tail.jpg")
            ffmpeg.assert_not_called()
        self.assertEqual(list(target.iterdir()), [])

    def test_join_cleans_directory_when_marker_creation_fails(self):
        self.clip.write_bytes(b"clip")
        open_file = Path.open

        def fail_marker(path, *args, **kwargs):
            if path.name == media._JOIN_MARKER:
                raise OSError("marker failed")
            return open_file(path, *args, **kwargs)

        with mock.patch.object(Path, "open", fail_marker), mock.patch.object(
            media.subprocess, "run", return_value=SimpleNamespace(stdout="16,16")
        ), mock.patch.object(media, "has_audio", return_value=True):
            with self.assertRaisesRegex(OSError, "marker failed"):
                media.join([self.clip], self.out / "film.mp4")
        self.assertEqual(list(self.out.glob(".film.mp4.h3join.*")), [])

    def test_windows_workbench_probes_status_and_closes_handle(self):
        windows = SimpleNamespace(name="nt")
        handle = mock.MagicMock()
        for reply, expected in ((handle, "unlocked"), (FileNotFoundError(), "unlocked"),
                                (BlockingIOError(), "held"), (OSError(errno.EIO, "I/O"), "unreadable")):
            with self.subTest(expected=expected), mock.patch.object(jobs, "os", windows), \
                 mock.patch.object(control, "acquire_windows_worker_lock",
                                   side_effect=[reply]) as acquire:
                self.assertEqual(jobs.probe_worker_lock(self.out), expected)
                acquire.assert_called_once_with(self.out, create=False)
        handle.__exit__.assert_called_once()

    def test_windows_lock_closes_descriptor_on_negative_paths(self):
        lock_path = self.out / "inputs/worker.lock"
        lock_path.touch()
        for problem in ("unavailable", "io", "unsafe", "mismatch"):
            fd = os.open(lock_path, os.O_RDWR)
            msvcrt = None if problem == "unavailable" else mock.Mock(LK_NBLCK=1)
            if problem == "io":
                msvcrt.locking.side_effect = OSError(errno.EIO, "I/O")
            with self.subTest(problem=problem), mock.patch.object(control, "msvcrt", msvcrt), \
                 mock.patch.object(control, "open_safe_posix_worker_lock", return_value=fd), \
                 mock.patch.object(control, "_has_symlink_ancestor", return_value=problem == "unsafe"), \
                 mock.patch.object(control.os.path, "samestat", return_value=problem != "mismatch"):
                with self.assertRaises(OSError):
                    control.acquire_windows_worker_lock(self.out, create=False)
            with self.assertRaises(OSError) as closed:
                os.fstat(fd)
            self.assertEqual(closed.exception.errno, errno.EBADF)

    def test_windows_lock_can_probe_read_only_descriptor_without_dir_fd(self):
        lock = self.out / "inputs/worker.lock"
        lock.touch()
        real_open = os.open
        fdopen = os.fdopen

        def open_stream(fd, mode):
            if mode == "r+b":
                raise OSError(errno.EINVAL, "read-only descriptor")
            return fdopen(fd, mode)

        def read_only(path, flags, *args, **kwargs):
            if flags & os.O_RDWR:
                raise PermissionError(errno.EROFS, "read-only")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), \
             mock.patch.object(control.os, "open", side_effect=read_only), \
             mock.patch.object(control.os, "fdopen", side_effect=open_stream), \
             mock.patch.object(control, "msvcrt", mock.Mock(LK_NBLCK=1)):
            with control.acquire_windows_worker_lock(self.out, create=False) as handle:
                self.assertEqual(handle.mode, "rb")

    def test_save_frame_failure_preserves_legacy_unbilled_frame_incomplete(self):
        frame = self.out / "frames/s1-1.png"
        frame.parent.mkdir(parents=True, exist_ok=True)
        frame.write_bytes(b"legacy-png")
        pending = {"key": "s1-1", "task": "ft1", "cny": 0.36, "prompt": "retry"}
        storyboard.save_frame_failure({"output_dir": str(self.out)}, pending, "failed", None)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertEqual(saved["cny"], 0.36)
        self.assertIs(saved["billing_complete"], False)

    def test_join_marker_cleanup_error_preserves_original_error(self):
        real_open = Path.open
        clip = self.out / "clips/seg1.mp4"
        clip.write_bytes(b"mp4")

        def fail_marker(path_obj, mode="r", *args, **kwargs):
            if path_obj.name == media._JOIN_MARKER and mode == "xb":
                raise OSError(errno.ENOSPC, "disk full")
            return real_open(path_obj, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", autospec=True, side_effect=fail_marker), \
             mock.patch.object(media.subprocess, "run", return_value=SimpleNamespace(stdout="16,16")), \
             mock.patch.object(media, "has_audio", return_value=True), \
             mock.patch.object(Path, "rmdir", side_effect=OSError(errno.EIO, "rmdir io")):
            with self.assertRaises(OSError) as ctx:
                media.join([clip], self.out / "out.mp4")
        self.assertEqual(ctx.exception.errno, errno.ENOSPC)


if __name__ == "__main__":
    unittest.main()
