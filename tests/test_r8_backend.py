"""Offline regressions for the Run 7 Pass 3 blocking findings."""
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import colab_runtime, config, control, film, frames, http, media, rh
from h3ref.i18n import use_lang
from scripts import prepare_downgrade as downgrade
from workbench import jobs, segments, storyboard
from workbench.inputs import InputError


ROOT = Path(__file__).resolve().parents[1]
REVISION = "a" * 32


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLI = load_module("r8_cli", ROOT / "h3ref.py")


class RunEightBackendTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name).resolve()
        for name in ("inputs", "frames", "clips"):
            (self.out / name).mkdir()
        self.job = film.Job(self.out)
        self.frame = self.out / "frames/s1-1.png"
        self.frame_edit = self.out / "inputs/frame-edit.json"
        self.segment_edit = self.out / "inputs/segment-edit.json"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"output_dir": str(self.out), "kind": "film", "operation": "frames",
                        "film": self.script, "frames": "shot", "demo": False, "lang": "en"}
        jobs.write_json(self.out / "inputs/film.json", self.script)
        self.args = SimpleNamespace(image=[], seed=1, seconds=8, aspect="9:16", check=False)

    def link(self, path, target, *, directory=False):
        try:
            path.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError) as exc:
            if os.name == "nt":
                self.skipTest(f"Symlink unavailable: {exc}")
            raise

    def pending_frame(self, **fields):
        pending = {"key": "s1-1", "revision": REVISION, "previous": {}, **fields}
        jobs.write_json(self.frame_edit, pending)
        return pending

    def pending_segment(self, *, with_clip=True, **record):
        jobs.write_json(self.segment_edit, {"revision": REVISION, "number": 1, "previous": {},
                                           "generated": bool(record.get("file"))})
        staged = film.Job(self.out / "inputs" / f"segment-{REVISION}")
        (staged.dir / "clips").mkdir(exist_ok=True)
        if with_clip:
            for name in ("seg1.mp4", "seg1-last.jpg"):
                (staged.dir / "clips" / name).write_bytes(b"staged")
        staged.state["segs"]["0"] = record
        staged.save()
        return staged

    def stage_frames(self):
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}
        return film.stage_frames(self.job, self.script, planned, pictures,
                                 optimize_storyboard=False, resume_tasks=True)

    def live_frame(self):
        return film.Job(self.out).state["frames"]["s1-1"]

    def regenerate_segment(self):
        req = {**self.request, "operation": "segment", "segment": 1, "segment_revision": REVISION}
        with mock.patch.object(media, "duration", return_value=8):
            segments._regenerate(req)

    def test_d01_cleanup_warning_does_not_strand_publication(self):
        self.pending_segment(file="clips/seg1.mp4", cny=1)
        self.request["lang"] = "zh-CN"
        stderr = io.StringIO()
        with mock.patch.object(film, "_recover_segment_submit_backups", side_effect=OSError("cleanup denied")), redirect_stderr(stderr):
            self.regenerate_segment()
        with use_lang("zh-CN"):
            expected = film.message("film_assembly_cleanup_failed", path=self.out / "clips/seg1.mp4",
                                    detail=OSError("cleanup denied"))
        self.assertIn(expected, stderr.getvalue())
        self.assertTrue(json.loads(self.segment_edit.read_text())["applied"])

    def test_d02_failed_edit_preserves_other_live_task_and_deduplicates(self):
        for live in ({"task": "live", "billed_task": "live", "cny": 2},
                     {"submission_unknown": True, "submission_attempt": "live-attempt"}):
            with self.subTest(live=live):
                self.job.state["frames"]["s1-1"] = live.copy()
                self.job.save()
                draft = self.pending_frame(task="failed", cny=1, prompt="edit")
                for _ in range(2):
                    storyboard.save_frame_failure(self.request, draft, "expired", None)
                saved = self.live_frame()
                for field in ("task", "billed_task", "submission_unknown", "submission_attempt"):
                    self.assertEqual(saved.get(field), live.get(field))
                self.assertEqual(saved["cny"], live.get("cny", 0) + 1)
                self.assertEqual(saved["billed_edit_revision"], REVISION)

    def test_d03_unsettled_flags_override_failure_when_discarding(self):
        for lock in ({"downloaded": True}, {"submission_unknown": True}):
            draft = self.pending_frame(task_failed=True, **lock)
            with self.subTest(lock=lock, gate="discard"):
                with self.assertRaises(InputError):
                    jobs._require_discardable_frame_edit(self.out, draft, "frame_operation")
            with self.subTest(lock=lock, gate="routing"):
                self.assertFalse(jobs._frame_edit_safe_to_route_away(draft, False, out_dir=self.out))

    def test_d04_charged_failed_poll_keeps_live_image_unpriced(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                Image.new("RGB", (1, 1)).save(self.frame)
                live = {"task": "paid", "error": "interrupted"}
                if recorded:
                    live["file"] = str(self.frame)
                self.job.state["frames"]["s1-1"] = live
                self.job.save()
                saved_completeness = []
                save = self.job.save

                def capture_save(*, durable=False):
                    record = self.job.state["frames"]["s1-1"]
                    if durable and record.get("billed_task") == "paid":
                        saved_completeness.append(record["billing_complete"])
                    save(durable=durable)

                with mock.patch.object(frames, "poll", return_value={"state": "failed", "cny": 1, "error": "rejected"}), \
                     mock.patch.object(self.job, "save", side_effect=capture_save):
                    self.assertEqual(self.stage_frames(), ["s1-1"])
                saved = self.live_frame()
                self.assertEqual(saved["cny"], 1)
                self.assertFalse(saved["billing_complete"])
                self.assertTrue(saved_completeness)
                self.assertEqual(set(saved_completeness), {False})

    def test_d04_probe_error_does_not_clear_file_or_complete_bill(self):
        self.job.put("frames", "s1-1", task="paid", error="interrupted", file=str(self.frame))
        with mock.patch.object(control, "require_nonempty_regular_file", side_effect=[False, OSError("unreadable frame"), False]), \
             mock.patch.object(frames, "poll", return_value={"state": "failed", "cny": 1, "error": "rejected"}):
            self.stage_frames()
        saved = self.live_frame()
        self.assertEqual(saved["file"], str(self.frame))
        self.assertEqual(saved["cny"], 1)
        self.assertFalse(saved["billing_complete"])
        self.assertIn("unreadable frame", saved["error"])

    def test_d04_expired_rescue_keeps_billing_incomplete(self):
        Image.new("RGB", (1, 1)).save(self.frame)
        self.job.put("frames", "s1-1", task="paid")
        with mock.patch.object(frames, "poll", return_value={"state": "failed", "error": "expired", "expired": True}):
            self.assertEqual(self.stage_frames(), [])
        self.assertFalse(self.live_frame()["billing_complete"])

    def test_d05_unknown_failed_edit_stays_eligible_for_late_charge(self):
        (self.out / "inputs" / f"frame-{REVISION}.png").write_bytes(b"unpriced")
        for prior in (None, 3):
            with self.subTest(prior=prior):
                self.job.save()
                draft = self.pending_frame(task="paid", prompt="edit", prior_cny=prior)
                for _ in range(2):
                    storyboard.save_frame_failure(self.request, draft, "failed", None)
                self.assertIsNone(self.live_frame().get("billed_task"))
                self.assertEqual(self.live_frame()["cny"], prior)
                draft["cny"] = 2
                for _ in range(2):
                    storyboard.save_frame_failure(self.request, draft, "failed", None)
                self.assertEqual(self.live_frame()["cny"], (prior or 0) + 2)

    def test_d05_taskless_edit_deduplicates_stashed_charge_by_revision(self):
        (self.out / "inputs" / f"frame-{REVISION}.png").write_bytes(b"unpriced")
        draft = self.pending_frame(prior_cny=1, prompt="edit")
        for _ in range(2):
            storyboard.save_frame_failure(self.request, draft, "failed", None)
        saved = self.live_frame()
        self.assertEqual(saved["cny"], 1)
        self.assertEqual(saved["billed_edit_revision"], REVISION)
        self.assertFalse(saved["billing_complete"])

    def test_d05_late_edit_charge_preserves_other_tasks_billing(self):
        self.job.put("frames", "s1-1", task="live", billed_task="live", cny=4)
        draft = self.pending_frame(task="failed", prior_cny=3, prompt="edit")
        for _ in range(2):
            storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertEqual(self.live_frame()["cny"], 7)
        draft["cny"] = 2
        jobs.write_json(self.frame_edit, draft)
        self.assertEqual(jobs._pending_edit_billing(self.out, {"frames": {"s1-1": self.live_frame()}})[1], 2)
        for _ in range(2):
            storyboard.save_frame_failure(self.request, draft, "failed", None)
        saved = self.live_frame()
        self.assertEqual((saved["task"], saved["billed_task"], saved["cny"]), ("live", "live", 9))

    def test_d05_frame_publish_replaces_stale_unconfirmed_ledger(self):
        previous = {"cny": 2, "unconfirmed_billing": {"task": "older", "prior_complete": True}}
        self.job.put("frames", "s1-1", **previous)
        self.pending_frame(task="paid", prompt="edit", downloaded=True, previous=previous, prior_cny=1)
        (self.out / "inputs" / f"frame-{REVISION}.png").write_bytes(b"unpriced")
        storyboard.regenerate(self.request)
        saved = self.live_frame()
        self.assertIsNone(saved["billed_task"])
        self.assertEqual(saved["unconfirmed_billing"]["task"], "paid")
        self.assertFalse(saved["billing_complete"])
        self.assertEqual(saved["cny"], 3)

    def test_d06_unknown_repoll_preserves_incomplete_bill_and_prior_status(self):
        record = {"cny": 2, "billing_complete": False,
                  "unconfirmed_billing": {"task": "paid", "prior_complete": True}}
        unknown = film._settled_billing(record, {"cny": None}, "paid", resumed=True)
        self.assertFalse(unknown["billing_complete"])
        self.assertTrue(unknown["unconfirmed_billing"]["prior_complete"])
        complete = film._settled_billing(unknown, {"cny": 1}, "paid", resumed=True)
        self.assertEqual((complete["cny"], complete["billing_complete"]), (3, True))

    def test_d07_partial_charge_is_replaced_without_counting_it_twice(self):
        record = {"prior_cny": 2, "prior_coins": 6, "prior_run_s": 4}
        partial = {"cny": 0.5, "run_s": 2, "billing_complete": False}
        for poll in (partial, partial, {"cny": None}):
            record = film._settled_billing(record, poll, "paid", resumed=True, segment=True)
            self.assertEqual((record["cny"], record["run_s"], record["billing_complete"]), (2.5, 6, False))
        complete = {"cny": 1.5, "coins": 3, "run_s": 2, "billing_complete": True}
        for _ in range(2):
            record = film._settled_billing(record, complete, "paid", resumed=True, segment=True)
            self.assertEqual((record["cny"], record["coins"], record["run_s"], record["billing_complete"]), (3.5, 9, 6, True))

    def test_d07_provider_repoll_corrects_durable_partial_charge(self):
        self.job.put("segs", "0", task="paid", phase="poll", prior_cny=2, prior_coins=6)
        partial = {"state": "done", "cny": 0.5, "billing_complete": False, "url": "fixture"}
        complete = {"state": "done", "cny": 1.5, "coins": 3, "billing_complete": True, "url": "fixture"}
        segment = {"idx": 0, "seconds": 8}
        with mock.patch.object(rh, "poll", return_value=partial), \
             mock.patch.object(http, "download", side_effect=OSError("cdn")), self.assertRaisesRegex(OSError, "cdn"):
            film.gen_segment(self.job, self.script, segment, [], reference_paths=[])
        reopened = film.Job(self.out)
        with mock.patch.object(rh, "poll", return_value=complete), \
             mock.patch.object(http, "download", side_effect=lambda _, path: path.write_bytes(b"clip")), \
             mock.patch.object(media, "duration", return_value=8), \
             mock.patch.object(media, "last_frame", side_effect=lambda _, path: path.write_bytes(b"tail")):
            saved = film.gen_segment(reopened, self.script, segment, [], reference_paths=[])
        self.assertEqual((saved["cny"], saved["coins"], saved["billing_complete"]), (3.5, 9, True))

    def test_d08_stashed_cost_does_not_price_current_output(self):
        for field in ("file", "downloaded"):
            with self.subTest(field=field):
                record = {"prior_cny": 2, field: True}
                film.collapse_prior_billing(record)
                self.assertEqual(record["cny"], 2)
                self.assertFalse(record["billing_complete"])

    def test_d08_disk_only_pending_output_keeps_billing_incomplete(self):
        self.pending_frame(prior_cny=2)
        (self.out / "inputs" / f"frame-{REVISION}.png").write_bytes(b"frame")
        self.pending_segment(prior_cny=3)
        self.assertEqual(jobs._pending_edit_billing(self.out, self.job.state), (False, 2, 3, 0))

    def test_d09_staged_segment_carries_prior_charges_into_published_record(self):
        self.pending_segment(file="clips/seg1.mp4", task="paid", billed_task="paid", prior_cny=2, prior_run_s=4)
        # Exercise publication of the legacy staged record without re-polling the provider.
        with mock.patch.object(segments, "staged_download_available", return_value=True), \
             mock.patch.object(film, "segment_download_complete", return_value=True):
            self.regenerate_segment()
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual((saved["cny"], saved["run_s"], saved["billing_complete"], saved.get("billed_task")),
                         (2, 4, False, None))

    def test_d10_taskless_paid_edit_blocks_submission(self):
        self.pending_frame(cny=1, prompt="edit")
        with mock.patch.object(storyboard, "plan", side_effect=AssertionError("must reject before planning")):
            with self.assertRaises(InputError):
                storyboard.regenerate(self.request)

    def test_d10_taskless_paid_edit_appears_in_unsettled_scan(self):
        self.pending_frame(cny=1)
        blockers, _, _ = jobs._scan_unsettled_tasks(self.out, "film")
        self.assertEqual([item["kind"] for item in blockers], ["frame_edit"])
        self.assertFalse(jobs._scan_unsettled_tasks(self.out, "film", demo=True)[0])

    def test_d11_running_poll_unbinds_legacy_clip_before_download(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"old pixels")
        jobs.write_json(self.job.file, {"task": "paid", "h3": "prompt", "phase": "download", "file": str(clip)})
        with mock.patch.object(rh, "poll", side_effect=[{"state": "running"}, {"state": "done", "cny": 1, "url": "new"}]), \
             mock.patch.object(CLI.time, "sleep"), mock.patch.object(http, "download", side_effect=OSError("cdn")), \
             self.assertRaisesRegex(OSError, "cdn"):
            CLI._cmd_one_locked(self.args, self.out)
        state = json.loads(self.job.file.read_text())
        self.assertIsNone(state.get("media_task"))
        self.assertIsNone(state["file"])

    def test_d12_frame_acceptance_reports_task_when_fsync_fails(self):
        def sync(_):
            state, _ = control.safe_read_state_json(self.job.file)
            if (state or {}).get("frames", {}).get("s1-1", {}).get("task") == "paid":
                if not sync.failed:
                    sync.failed = True
                    raise OSError("sync failed")

        sync.failed = False
        stderr = io.StringIO()
        with mock.patch.object(frames, "submit", return_value="paid"), \
             mock.patch.object(control, "fsync_directory", side_effect=sync), redirect_stderr(stderr):
            self.assertEqual(self.stage_frames(), ["s1-1"])
        self.assertIn("Accepted task paid for frame s1-1; state save failed", stderr.getvalue())
        self.assertEqual(self.live_frame()["task"], "paid")

    def test_d13_error_save_preserves_accepted_segment_after_replace(self):
        self.job.put("segs", "0", h3="prompt")
        real_sync = control.fsync_directory

        def sync(path):
            state, _ = control.safe_read_state_json(self.job.file)
            if path == self.out and state["segs"]["0"].get("task") == "paid":
                raise OSError("post-replace sync failed")
            real_sync(path)

        with mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}), \
             mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", return_value="paid"), \
             mock.patch.object(control, "fsync_directory", side_effect=sync), mock.patch.object(rh, "poll") as poll:
            with self.assertRaisesRegex(OSError, "post-replace sync failed"):
                film.gen_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])
            poll.assert_not_called()
        self.assertEqual(film.Job(self.out).state["segs"]["0"].get("task"), "paid")

    def test_d14_workbench_pipeline_blocks_unapplied_frame_assets(self):
        with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1"}):
            self.pending_frame(cny=2)
            self.assertEqual(film._workbench_activity_locked(self.out), self.frame_edit)
            self.pending_frame()
            (self.out / "inputs" / f"frame-{REVISION}.png").write_bytes(b"staged frame")
            self.assertEqual(film._workbench_activity_locked(self.out), self.frame_edit)
            self.pending_frame(task_failed=True)
            self.assertIsNone(film._workbench_activity_locked(self.out))

    def test_d15_rewrite_recovers_redo_before_reading_context(self):
        clip = self.out / "clips/seg1.mp4"
        for rewrite in (segments.prepare_rewrite_prompts, segments._execute_rewrite_targets):
            with self.subTest(rewrite=rewrite.__name__):
                clip.unlink(missing_ok=True)
                backup = clip.parent / ".redo-pending"
                backup.mkdir(exist_ok=True)
                (backup / ".pending").write_bytes(b"h3-redo-pending\nABSENT\n")
                (backup / clip.name).write_bytes(b"backup")

                def stop_at_context(*_):
                    self.assertTrue(clip.is_file())
                    self.assertEqual(clip.read_bytes(), b"backup")
                    raise InputError("segment_locked", number=1)

                with mock.patch.object(segments, "read_context", side_effect=stop_at_context), self.assertRaises(InputError):
                    rewrite(self.request)

    def test_d16_entrypoints_reject_symlink_before_worker_lock(self):
        link = self.out / "linked-output"
        target = self.out / "actual-output"
        target.mkdir()
        self.link(link, target, directory=True)
        for start in (lambda: film.run(link, None), lambda: CLI.cmd_one(SimpleNamespace(out=link))):
            with self.subTest(start=start), mock.patch.object(film, "hold_posix_worker_lock") as lock, \
                 mock.patch.object(film, "_run_locked"), mock.patch.object(CLI, "_cmd_one_locked"):
                with self.assertRaisesRegex(OSError, "Unsafe job directory"):
                    start()
                lock.assert_not_called()

    def test_d17_downgrade_rejects_clipless_billing(self):
        for records in ({"segs": {"0": {"task": "paid", "coins": 2}}},
                        {"segs": {"0": {"run_s": 2}}},
                        {"frames": {"s1-1": {"task": "paid", "task_failed": True, "cny": 1}}},
                        {"frames": {"s1-1": {"cny": 1}}}):
            with self.subTest(records=records):
                jobs.write_json(self.job.file, records)
                with self.assertRaises(ValueError):
                    downgrade._inspect_film(self.out, {"demo": False})
        jobs.write_json(self.job.file, {})
        self.pending_segment(with_clip=False, task="paid", coins=2)
        with self.assertRaises(ValueError):
            downgrade._inspect_film(self.out, {"demo": False})

    def test_d17_downgrade_rejects_taskless_paid_single_clip_without_media(self):
        jobs.write_json(self.job.file, {"cny": 2})
        with self.assertRaises(ValueError):
            downgrade._inspect_one(self.out, {"demo": False})

    def test_d18_stashed_totals_are_visible_in_snapshot_and_disk_summary(self):
        self.job.put("frames", "s1-1", prior_cny=2)
        self.job.put("segs", "0", prior_cny=3, prior_run_s=4)
        jobs.write_json(self.out / "inputs/request.json", self.request)
        jobs.write_json(self.out / "inputs/film.json", self.script)
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        record = {key: self.request[key] for key in ("kind", "demo", "lang", "operation", "output_dir")}
        record.update(id="job", status="paused", created_at="2026-12-06T00:00:00+0000",
                      has_unsettled_tasks=False, state_unreadable=False)
        runner.records["job"] = record
        runner.save(record)
        self.assertEqual(runner._compute_disk_summary(record)["cost_cny"], 5)
        snapshot = runner.snapshot("job")
        self.assertEqual((snapshot["cost"]["total_cny"], snapshot["cost"]["gpu_seconds"]), (5, 4))

    def test_d18_scan_flags_invalid_stashed_billing(self):
        self.job.put("frames", "s1-1", prior_cny="bad")
        self.assertTrue(jobs._scan_unsettled_tasks(self.out, "film")[2])

    @unittest.skipUnless(os.name == "posix", "POSIX descriptor traversal")
    def test_d19_posix_detects_lstat_without_advertised_capability(self):
        with mock.patch.object(os, "supports_dir_fd", os.supports_dir_fd - {os.lstat}):
            local_control = load_module("h3ref.control_r8_probe", ROOT / "h3ref/control.py")
        self.assertTrue(local_control._POSIX_TRAVERSAL_CAPABLE)
        self.assertTrue(local_control._POSIX_RENAME_AT_CAPABLE)

    def test_d20_batch_cannot_adopt_old_frame_on_poll_or_download_error(self):
        Image.new("RGB", (1, 1)).save(self.frame)
        old = self.frame.read_bytes()
        for status in (RuntimeError("offline"), config.MissingConfiguration("APIMart"),
                       {"state": "done", "cny": 1, "url": "new"},
                       {"state": "done", "url": None}):
            with self.subTest(status=status):
                self.job.state["frames"]["s1-1"] = {"task": "paid"}
                self.job.save()
                poll_options = {"side_effect": status} if isinstance(status, BaseException) else {"return_value": status}
                with mock.patch.object(frames, "poll", **poll_options), \
                     mock.patch.object(http, "download", side_effect=OSError("cdn")):
                    try:
                        result = self.stage_frames()
                    except config.MissingConfiguration:
                        result = ["s1-1"]
                self.assertEqual(result, ["s1-1"])
                self.assertIsNone(self.live_frame().get("file"))
                self.assertTrue(frames.task_pending(self.live_frame()))
                self.assertEqual(self.frame.read_bytes(), old)

    def test_d21_stderr_reader_timeout_never_waits_for_inherited_pipe(self):
        real_popen, real_join = subprocess.Popen, threading.Thread.join
        signal_file = self.out / "child-exited"
        inherited_writer = None
        child_script = (
            "import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
            "end=time.monotonic()+10; "
            "exec('while not p.exists() and time.monotonic()<end:\\n time.sleep(0.01)')"
        )
        def spawn(_cmd, **kwargs):
            nonlocal inherited_writer
            read_fd, write_fd = os.pipe()
            try:
                # Keep a separate handle so cleanup can wait for and reap the inherited writer.
                inherited_writer = real_popen([sys.executable, "-c", child_script, str(signal_file)],
                                              cwd=ROOT, stderr=write_fd)
                proc = real_popen([sys.executable, "-c", "pass"], cwd=ROOT,
                                  **{**kwargs, "stderr": write_fd})
                proc.stderr = os.fdopen(read_fd, "rb", buffering=0)
                return proc
            except BaseException:
                os.close(read_fd)
                raise
            finally:
                os.close(write_fd)

        def short_join(reader, timeout=None):
            return real_join(reader, timeout=min(timeout, 0.1) if timeout is not None else None)

        with mock.patch.object(media.subprocess, "Popen", side_effect=spawn), \
             mock.patch.object(threading.Thread, "join", short_join):
            import time

            start = time.monotonic()
            try:
                media.ff("input")
                elapsed = time.monotonic() - start
            finally:
                signal_file.touch()
                if inherited_writer is not None:
                    try:
                        inherited_writer.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        inherited_writer.kill()
                        inherited_writer.wait(timeout=3)
            # gstack-timing-ok: Returning before the inherited pipe reaches EOF is the regression contract.
            self.assertLess(elapsed, 1.5)

    def test_d22_drive_auth_url_survives_reader_truncation(self):
        url = "https://accounts.google.com/o/oauth2/auth?client_id=fixture"
        for offset in (colab_runtime.MAX_READER_LINE_BYTES - 5,
                       colab_runtime.MAX_READER_LINE_BYTES + 32,
                       colab_runtime.MAX_READER_LINE_BYTES + colab_runtime._REDACT_OVERLAP_BYTES + 8):
            with self.subTest(offset=offset):
                manager = colab_runtime.ColabRuntimeManager(self.out, drive_auth_timeout=0.4)
                slot = manager._slot("primary")
                seen = []
                payload = "x" * (offset - 1) + " " + url + "\nPress Enter after you have granted access\n"

                def poll():
                    if slot.active_state == "awaiting_drive_auth":
                        seen.append(slot.auth_url)
                        return 0
                    return None if not child.stdout.closed else 0

                child = mock.Mock(stdout=io.StringIO(payload), stdin=io.StringIO())
                child.poll.side_effect = poll
                child.wait.return_value = 0
                with mock.patch.object(colab_runtime.subprocess, "Popen", return_value=child):
                    manager._run_drivemount_once("colab", "keyring", "fixture", {})
                self.assertEqual(seen, [url])

    def test_c01_disk_only_staged_clip_reports_publishing_lock(self):
        self.pending_segment()
        context = segments.read_context(self.request)
        self.assertTrue(segments.view(self.request, [], True, context=context)[0]["publishing"])
        with self.assertRaises(InputError) as caught:
            segments._require_unlocked_pending_edit(self.request, context)
        self.assertEqual(caught.exception.key, "segment_publishing")

    def test_c02_failed_edit_transfer_preserves_incomplete_prior_media(self):
        self.job.put("frames", "s1-1", task="live", billing_complete=False,
                     unconfirmed_billing={"task": "another", "prior_complete": True})
        Image.new("RGB", (1, 1)).save(self.frame)
        draft = self.pending_frame(task="failed", cny=1, prompt="edit")
        storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertFalse(self.live_frame()["unconfirmed_billing"]["prior_complete"])

    def test_c02_failed_segment_transfer_does_not_restore_overflowed_prior(self):
        live = {"task": "live", "cny": 1e308, "billing_complete": False,
                "unconfirmed_billing": {"task": "live", "prior_complete": True}}
        pending = {"number": 1, "revision": REVISION}
        staged = {"task": "failed", "terminal_failed": True, "cny": 1e308}
        self.assertTrue(segments._transfer_failed_staged_billing(live, pending, staged))
        self.assertFalse(live["unconfirmed_billing"]["prior_complete"])

    def test_c03_resumed_frame_settlement_clears_old_revision(self):
        self.job.put("frames", "s1-1", task="paid", revision=REVISION, prior_cny=2)
        with mock.patch.object(frames, "poll", return_value={"state": "done", "cny": 1, "url": "new"}), \
             mock.patch.object(http, "download", side_effect=lambda _, path: Image.new("RGB", (2, 2)).save(path)):
            self.assertEqual(self.stage_frames(), [])
        self.assertIsNone(self.live_frame()["revision"])

    def test_c04_corrupt_frame_edit_missing_prompt_keeps_failure(self):
        draft = self.pending_frame(task="paid")
        storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertEqual(self.live_frame()["failed_prompt"], "")

    def test_d07_partial_unknown_repoll_omits_file_and_dedups_prior_run_s(self):
        record = {"prior_cny": 2, "prior_coins": 6, "prior_run_s": 4}
        record = film._settled_billing(record, {"cny": None, "run_s": 100, "billing_complete": False},
                                       "paid", resumed=True, segment=True)
        record = film._settled_billing(record, {"cny": 1.0, "run_s": 100, "billing_complete": False},
                                       "paid", resumed=True, segment=True)
        # Oscillating smaller partial keeps the higher recorded partial cost.
        record = film._settled_billing(record, {"cny": 0.5, "run_s": 100, "billing_complete": False},
                                       "paid", resumed=True, segment=True)
        self.assertEqual(record["cny"], 3.0)
        # Unknown poll after partial must never leak "file" into st.update(file=None, **billing).
        expired = film._settled_billing(record, {"cny": None}, "paid", resumed=True, segment=True)
        self.assertNotIn("file", expired)
        self.assertFalse(expired["billing_complete"])
        target = {"file": "clip.mp4"}
        target.update(file=None, **expired)
        complete = film._settled_billing(expired, {"cny": 1.5, "coins": 3, "run_s": 100, "billing_complete": True},
                                         "paid", resumed=True, segment=True)
        self.assertEqual((complete["cny"], complete["coins"], complete["run_s"], complete["billing_complete"]),
                         (3.5, 9, 104, True))
        # Corrupt non-dict prior fails closed without crashing.
        corrupt = {"cny": 2.5, "unconfirmed_billing": {"task": "paid", "partial": {"cny": 0.5}, "prior": "bad"}}
        safe = film._settled_billing(corrupt, {"cny": 1.5, "billing_complete": True}, "paid", resumed=True, segment=True)
        self.assertFalse(safe["billing_complete"])
        self.assertNotIn("file", safe)

    def test_d09_corrupt_unconfirmed_prior_does_not_crash_segment_publish(self):
        self.pending_segment(file="clips/seg1.mp4", task="paid", cny=1.5, prior_run_s=4, billing_complete=False,
                             unconfirmed_billing={"task": "paid", "prior_complete": True, "prior": "bad"})
        with mock.patch.object(segments, "staged_download_available", return_value=True), \
             mock.patch.object(film, "segment_download_complete", return_value=True):
            self.regenerate_segment()
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual((saved["cny"], saved["run_s"]), (1.5, 4))
        self.assertIs(saved["unconfirmed_billing"]["prior_complete"], False)

    def test_d02_failed_edit_without_valid_revision_over_live_task_raises_and_keeps_edit_rev(self):
        self.job.put("frames", "s1-1", task="live", billed_task="live", cny=2)
        bad_rev = self.pending_frame(task="stale", revision="../bad", cny=1, prompt="edit")
        with self.assertRaises(InputError):
            storyboard.save_frame_failure(self.request, bad_rev, "failed", None)
        self.assertEqual(self.live_frame()["cny"], 2)
        self.job.put("frames", "s1-1", task="live", billed_task=None, cny=2, billed_edit_revision=REVISION,
                     unconfirmed_billing={"task": "live", "prior_complete": True, "edit_revision": REVISION})
        same_task = self.pending_frame(task="live", revision="b" * 32, cny=1, prompt="edit")
        storyboard.save_frame_failure(self.request, same_task, "failed", None)
        self.assertEqual(self.live_frame()["unconfirmed_billing"], {"edit_revision": REVISION})

    def test_d16_paused_cli_diagnostic_survives_midrun_symlink_swap(self):
        link = self.out / "linked-paused"
        target = self.out / "actual-paused"
        target.mkdir()
        self.link(link, target, directory=True)
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", ["h3ref.py", "film", str(link)]), \
             mock.patch.object(film, "run", side_effect=control.JobPaused()), \
             redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                CLI.main()
        self.assertEqual(caught.exception.code, control.EXIT_CODE_PAUSED)
        self.assertIn("JOB_PAUSED:", stderr.getvalue())
        self.assertNotIn(str(target), stderr.getvalue())
