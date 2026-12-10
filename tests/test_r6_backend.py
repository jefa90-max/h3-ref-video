"""Regression coverage for interrupted media recovery and cumulative billing."""
import errno
import importlib.util
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from h3ref import comfy, config, control, film, frames, media
from scripts import prepare_downgrade
from workbench import inputs, jobs, segments, storyboard
try:
    from tests.test_job_pause_stop import _sample_film
except ModuleNotFoundError:
    from test_job_pause_stop import _sample_film


class BackendRunSix(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.out = self.root / "output"
        (self.out / "inputs").mkdir(parents=True)
        (self.out / "clips").mkdir()
        self.job = film.Job(self.out)
        self.clip = self.out / "clips/seg1.mp4"
        self.tail = self.out / "clips/seg1-last.jpg"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"kind": "film", "output_dir": str(self.out), "operation": "pipeline",
                        "demo": False, "lang": "en", "frames": "none", "film": self.script,
                        "optimize_storyboard": False}

    def register(self, *, status="paused", frame_mode="none"):
        runner = jobs.Jobs(self.root, self.root / "storage")
        self.addCleanup(runner.close)
        script = _sample_film(self.root, shots=1)
        script["shots"][0]["end"] = 8
        self.request.update(film=script, frames=frame_mode)
        jobs.write_json(self.out / "inputs/film.json", script)
        jobs.write_json(self.out / "inputs/request.json", self.request)
        record = {**self.request, "id": "job", "created_at": "2026-12-04T00:00:00+00:00",
                  "operation_id": "op", "status": status, "error": None}
        runner.records["job"] = record
        runner.save(record)
        return runner, record

    def stage_edit(self, **record):
        staged = film.Job(self.out / "inputs/segment-edit")
        (staged.dir / "clips").mkdir(parents=True, exist_ok=True)
        staged.put("segs", "0", **record)
        jobs.write_json(self.out / "inputs/segment-edit.json", {"revision": "edit", "number": 1, "previous": {}})
        return staged

    def test_r6_tail_write_failure_never_polls_or_marks_terminal(self):
        self.clip.write_bytes(b"clip")
        for exc in (OSError(errno.ENOSPC, "full"),
                    subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Read-only file system")):
            with self.subTest(exc=exc):
                self.job.put("segs", "0", task="paid", file=str(self.clip), cny=1, phase="tail", terminal_failed=False)
                with mock.patch.object(media, "last_frame", side_effect=exc), mock.patch.object(
                    film.rh, "poll", return_value={"state": "failed", "error": "expired"}
                ) as poll:
                    with self.assertRaises(type(exc)):
                        film._generate_segment(self.job, {}, {"idx": 0}, [])
                poll.assert_not_called()
                self.assertFalse(film.Job(self.out).state["segs"]["0"].get("terminal_failed"))

    def test_r6_redownload_crash_keeps_tail_phase(self):
        self.clip.write_bytes(b"broken")
        self.job.put("segs", "0", task="paid", cny=1, file=str(self.clip), phase="tail")

        def interrupted(url, out):
            out.write_bytes(b"partial")
            raise OSError("interrupted download")

        with mock.patch.object(media, "last_frame", side_effect=RuntimeError("last_frame failed to extract a frame from clip.mp4")), mock.patch.object(
            film.rh, "poll", return_value={"state": "done", "url": "offline", "cny": 1}
        ), mock.patch.object(film.http, "download", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted download"):
                film._generate_segment(self.job, {}, {"idx": 0}, [])
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["phase"], "tail")

    def test_r6_tail_pending_survives_invalidation_and_locks_mutation(self):
        self.clip.write_bytes(b"clip")
        self.tail.touch()
        record = {"task": "paid", "file": str(self.clip), "cny": 1, "phase": "tail"}
        self.assertEqual(film.invalidated_segment_records({"0": record}, "shot", [1], job_dir=self.out), {"0": record})
        self.assertTrue(segments.segment_mutation_locked(self.out, 1, record, {}, {}))
        self.assertFalse(segments.segment_mutation_locked(self.out, 1, {**record, "phase": None}, {}, {}))
        self.assertEqual(film.invalidated_segment_records({"junk": {}, "0": 5}, "shot", [1]), {})

    def test_r6_tail_pending_blocks_assembly(self):
        self.clip.write_bytes(b"clip")
        self.job.put("segs", "0", task="paid", file=str(self.clip), cny=1, phase="tail")
        self.assertFalse(segments.assembly_status(self.request)["ready"])
        self.tail.write_bytes(b"tail")
        self.assertTrue(segments.assembly_status(self.request)["ready"])

    def test_r6_staged_decode_and_zero_duration_recover_by_polling(self):
        self.request.update(operation="segment", segment=1, segment_revision="edit", drain_only=True)
        for bad_tail in (True, False):
            with self.subTest(bad_tail=bad_tail):
                self.clip.unlink(missing_ok=True)
                self.tail.unlink(missing_ok=True)
                jobs.write_json(self.out / "state.json", {"segs": {}})
                staged = self.stage_edit(task="paid", cny=1, file="staged.mp4", phase="tail")
                candidate = staged.dir / "clips/seg1.mp4"
                candidate_tail = staged.dir / "clips/seg1-last.jpg"
                candidate.write_bytes(b"broken")
                candidate_tail.unlink(missing_ok=True)
                if not bad_tail:
                    candidate_tail.write_bytes(b"stale tail")

                def extract(source, out):
                    if bad_tail and source.read_bytes() == b"broken":
                        raise subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Invalid data found")
                    out.write_bytes(b"new tail")

                with mock.patch.object(media, "last_frame", side_effect=extract), mock.patch.object(
                    media, "duration", side_effect=lambda path, *, require_video=False:
                    0 if require_video and path.read_bytes() == b"broken" else 8
                ), mock.patch.object(film.rh, "poll",
                    return_value={"state": "done", "url": "offline", "cny": 1}
                ) as poll, mock.patch.object(
                    film.http, "download", side_effect=lambda _, out: out.write_bytes(b"new clip")
                ):
                    segments._regenerate(self.request)
                poll.assert_called_once_with("paid")
                self.assertEqual(self.clip.read_bytes(), b"new clip")
                self.assertEqual(self.tail.read_bytes(), b"new tail")
                self.assertEqual(film.Job(self.out).state["segs"]["0"]["billed_task"], "paid")

    def test_r6_local_tail_drain_works_without_api_credentials(self):
        self.request["drain_only"] = True
        self.job.put("segs", "0", task="paid", cny=1, file=str(self.clip), phase="tail")
        self.clip.write_bytes(b"clip")
        with mock.patch.object(shutil, "which", return_value="installed"):
            inputs.preflight(self.request, {})
        self.assertTrue(inputs.has_alternate_drain_work(self.request, ["runninghub"], {}))
        with mock.patch.object(media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")), mock.patch.object(
            film.rh, "poll", side_effect=AssertionError("must not poll")
        ):
            film.stage_generate(self.job, self.script, [{"idx": 0}], {0: []}, "none", drain_only=True)
        self.assertTrue(self.tail.is_file())

    def test_r6_drain_recovers_local_tail_even_with_a_missing_sibling_key(self):
        script = _sample_film(self.root, shots=2)
        script["shots"][0].update(start=0, end=8)
        script["shots"][1].update(start=8, end=16)
        source = self.out / "inputs/film.json"
        jobs.write_json(source, script)
        local_clip = self.out / "clips/seg2.mp4"
        local_tail = self.out / "clips/seg2-last.jpg"
        local_clip.write_bytes(b"healthy local clip")
        self.job.put("segs", "0", task="needs-provider", provider="runninghub")
        self.job.put("segs", "1", task="local-only", provider="runninghub", file=str(local_clip), cny=1, phase="tail")
        self.request.update(film=script, drain_only=True)
        with mock.patch.object(shutil, "which", return_value="installed"):
            inputs.preflight(self.request, {})
        with mock.patch.object(
            film.rh, "poll", side_effect=config.MissingConfiguration("missing RunningHub configuration")
        ) as poll, mock.patch.object(media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")):
            with self.assertRaises(control.JobPaused):
                film.run(self.out, source, mode="none", drain_only=True)
        poll.assert_called_once_with("needs-provider")
        self.assertEqual(local_tail.read_bytes(), b"tail")

    def test_r6_providers_and_assembly_respect_live_terminal_failure(self):
        self.script["shots"].append({"start": 8, "end": 16, "action": "Stop."})
        self.clip.write_bytes(b"broken")
        self.job.put("segs", "0", terminal_failed=True, task="dead", provider="comfyui", file=str(self.clip), cny=1)
        options = {"VIDEO_PROVIDER": "runninghub"}
        self.assertEqual(inputs.needed_video_providers(self.request, options), ["comfyui"])
        (self.out / "clips/seg2.mp4").write_bytes(b"clip")
        self.job.put("segs", "1", task="live", provider="runninghub", file="seg2.mp4", cny=1, phase="tail")
        self.assertEqual(inputs.needed_video_providers(self.request, options), ["runninghub"])
        self.assertEqual(inputs.resumable_comfyui_state(self.request, options), ([], False))
        self.assertFalse(segments.assembly_status(self.request)["ready"])

    def test_r6_downgrade_blocks_billed_terminal_mp4_even_if_empty(self):
        self.job.put("segs", "0", cny=1, terminal_failed=True)
        self.clip.touch()
        with self.assertRaisesRegex(ValueError, "seg1.mp4"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})
        self.clip.unlink()
        self.job.state["segs"].clear()
        self.job.save()
        self.stage_edit(cny=1, terminal_failed=True)
        with self.assertRaisesRegex(ValueError, "segment-edit|segment-edit/state"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_r6_frame_acceptance_then_resume_counts_both_redraw_charges(self):
        planned = film.plan(self.script["shots"])
        pics = {0: [{"kind": "frame", "shot": 0}]}
        self.job.put("frames", "s1-1", file="old.png", revision="old", cny=1.25, billing_complete=False)

        def accept(*args, record, **kwargs):
            record(task="new-paid", error=None)
            raise control.JobPaused()

        with mock.patch.object(frames, "draw", side_effect=accept), self.assertRaises(control.JobPaused):
            film.stage_frames(self.job, self.script, planned, pics, optimize_storyboard=False)
        saved = film.Job(self.out)
        rec = saved.state["frames"]["s1-1"]
        self.assertTrue(frames.task_pending(rec))
        self.assertEqual(prepare_downgrade._errorless_pending_frames(saved.state, None)[0],
                         ["state.json:frames.s1-1 (task=new-paid)"])

        def draw(prompt, references, aspect, out, **kwargs):
            out.write_bytes(b"new frame")
            return 0.25

        with mock.patch.object(frames, "draw", side_effect=draw):
            film.stage_frames(saved, self.script, planned, pics, resume_tasks=True)
            (self.out / "frames/s1-1.png").unlink()
            film.stage_frames(saved, self.script, planned, pics, resume_tasks=True)
        rec = saved.state["frames"]["s1-1"]
        self.assertEqual((rec["cny"], rec["billing_complete"], rec["billed_task"]), (1.5, False, "new-paid"))
        self.assertFalse(any(field.startswith("prior_") for field in rec))

    def test_r6_segment_same_task_redownload_preserves_cumulative_billing(self):
        self.job.put("segs", "0", task="paid", file=str(self.clip), cny=1.25, coins=5, run_s=7, billing_complete=False)
        with mock.patch.object(film.rh, "poll", return_value={"state": "done", "url": "offline", "cny": 0.25,
                    "coins": 1, "run_seconds": 3}), mock.patch.object(
            film.http, "download", side_effect=lambda _, out: out.write_bytes(b"clip")
        ), mock.patch.object(media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")):
            rec = film._generate_segment(self.job, {}, {"idx": 0}, [])
        self.assertEqual((rec["cny"], rec["coins"], rec["run_s"], rec["billing_complete"]), (1.25, 5, 7, False))
        self.assertEqual(rec["billed_task"], "paid")

    def test_r6_terminal_staged_billing_is_transferred_once(self):
        runner, _ = self.register()
        self.job.put("segs", "0", cny=1.25, run_s=7, billing_complete=False)
        self.stage_edit(cny=0.25, run_s=2, task="dead", terminal_failed=True)
        for _ in range(2):
            segments.reconcile_pending_segment(self.out, keep_pending=True)
        saved = film.Job(self.out).state
        rec = saved["segs"]["0"]
        self.assertEqual((rec["cny"], rec["run_s"], rec["billing_complete"]), (1.5, 9, False))
        self.assertEqual(jobs._pending_edit_billing(self.out, saved)[2:], (0, 0))
        snapshot = runner.snapshot("job")
        self.assertEqual((snapshot["cost"]["video_cny"], snapshot["cost"]["gpu_seconds"]), (1.5, 9))
        self.assertFalse(snapshot["billing_complete"])

    def test_r6_failed_staged_billing_transfers_before_unlink_over_healthy_clip(self):
        self.clip.write_bytes(b"healthy clip")
        live = {"task": "previous", "file": str(self.clip), "cny": 1.25, "billing_complete": True}
        self.job.put("segs", "0", **live)
        self.stage_edit(cny=0.25, task="failed", terminal_failed=True, billing_complete=False)
        jobs.write_json(self.out / "inputs/segment-edit.json", {"revision": "edit", "number": 1, "previous": live})
        for _ in range(2):
            self.assertTrue(segments.reconcile_pending_segment(self.out, defer_unlink=True))
        saved = film.Job(self.out).state
        rec = saved["segs"]["0"]
        self.assertEqual((rec["cny"], rec["billing_complete"], rec["task"]), (1.5, False, "previous"))
        self.assertFalse(rec.get("terminal_failed"))
        self.assertEqual(jobs._pending_edit_billing(self.out, saved)[2:], (0, 0))
        segments.reconcile_pending_segment(self.out)
        self.assertFalse((self.out / "inputs/segment-edit.json").exists())

    def test_r6_replacing_a_failed_edit_keeps_its_charge_in_the_new_baseline(self):
        self.clip.write_bytes(b"healthy clip")
        live = {"task": "previous", "file": str(self.clip), "cny": 1.25, "billing_complete": True}
        self.job.put("segs", "0", **live)
        self.stage_edit(cny=0.25, task="failed", terminal_failed=True, billing_complete=False)
        jobs.write_json(self.out / "inputs/segment-edit.json", {"revision": "edit", "number": 1, "previous": live})
        preparation = {"number": 1, "revision": "replacement", "previous": live.copy()}
        with mock.patch.object(segments, "regeneration_plan", return_value=preparation):
            segments.prepare_regeneration(self.request, 1, None)
        self.assertEqual(preparation["previous"]["cny"], 1.5)
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["cny"], 1.5)

    def test_r6_downgrade_blocks_cumulative_unapplied_billing(self):
        self.job.put("segs", "0", cny=1.25)
        self.clip.write_bytes(b"live clip")
        self.clip.with_name("seg1-last.jpg").write_bytes(b"tail")
        self.stage_edit(cny=0.25)
        with self.assertRaisesRegex(ValueError, "segment-edit"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_r6_downgrade_requires_settling_stashed_billing(self):
        self.job.put("frames", "s1-1", prior_cny=1.25, cny=1.25)
        with self.assertRaisesRegex(ValueError, "frames.s1-1"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_r6_inaccessible_pid_identity_is_never_a_mismatch(self):
        pid = os.getpid() + 10
        with mock.patch.object(jobs, "process_alive", return_value=True), mock.patch.object(
            jobs, "capture_process_identity", return_value="win:123"
        ):
            self.assertFalse(jobs._pid_reused(pid, "inaccessible"))
            self.assertFalse(jobs._pid_identity_matches(pid, "inaccessible"))

    def test_r6_endpoint_label_handles_malformed_ipv6(self):
        self.assertEqual(comfy.endpoint_label("http://[::1:8188"), "")
        self.assertEqual(comfy.endpoint_label("http://:8188"), "")

    def test_r6_single_clip_cache_cannot_override_terminal_failure(self):
        spec = importlib.util.spec_from_file_location("h3ref_cli", Path(film.__file__).parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        jobs.write_json(self.out / "state.json", {"terminal_failed": True, "cny": 1})
        (self.out / "clip.mp4").write_bytes(b"broken")
        with self.assertRaises(RuntimeError):
            cli._cmd_one_locked(None, self.out)

    def test_r6_backup_read_rejects_a_mismatched_path(self):
        backup = self.out / "inputs/backup.json"
        backup.write_text("{}", encoding="utf-8")
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), mock.patch.object(
            os.path, "samestat", return_value=False
        ):
            with self.assertRaises(PermissionError):
                prepare_downgrade._safe_read_backup_text(backup)

    def test_r6_demo_live_billing_exempt_from_downgrade_checks(self):
        self.job.put("segs", "0", cny=None, billing_complete=False)
        prepare_downgrade._inspect_film(self.out, {"status": "succeeded", "demo": True})

    def test_r6_atomic_write_tolerates_unsupported_fsync(self):
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")):
            control.atomic_write_bytes_safe(self.out / "written", b"bytes")
        self.assertEqual((self.out / "written").read_bytes(), b"bytes")
        metadata = self.out / "inputs/worker.lock"
        with metadata.open("w+b") as handle, mock.patch.object(
            os, "fsync", side_effect=OSError(errno.EINVAL, "unsupported")
        ):
            control.write_posix_worker_lock_meta(handle.fileno(), {"source": "test"})
        self.assertIn(b'"source":"test"', metadata.read_bytes())

    def test_r6_mkdir_rejects_reparse_directory(self):
        with mock.patch.object(control, "stat_is_reparse_or_symlink", return_value=True):
            with self.assertRaises(OSError):
                control.safe_mkdir_child(self.out, "clips")

    def test_r6_control_write_rejects_replaced_temporary_identity(self):
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), mock.patch.object(
            os.path, "samestat", return_value=False
        ):
            with self.assertRaises(OSError):
                control.write_control_file(self.out, {"action": "pause"})
        self.assertFalse((self.out / "inputs/control.json").exists())

    def test_r6_pending_terminal_staged_charges_do_not_block_sibling_resume(self):
        runner, _ = self.register()
        script = self.request["film"]
        script["shots"].append({**script["shots"][0], "start": 8, "end": 16})
        self.request.update(operation="segment", segment=1, segment_revision="edit")
        runner.records["job"]["operation"] = "segment"
        jobs.write_json(self.out / "inputs/film.json", script)
        jobs.write_json(self.out / "inputs/request.json", self.request)
        live = {"task": "previous", "file": str(self.clip), "cny": 1}
        self.clip.write_bytes(b"healthy")
        self.job.put("segs", "0", **live)
        self.job.put("segs", "1", task="sibling", provider="runninghub")
        self.stage_edit(cny=0.25, task="failed", terminal_failed=True)
        jobs.write_json(self.out / "inputs/segment-edit.json", {"revision": "edit", "number": 1, "previous": live})
        review = storyboard.review_status(self.request, [])
        jobs.write_json(self.out / "inputs/review.json", {"confirmed_version": review["version"], "dirty_segments": []})
        self.assertTrue(runner.snapshot("job")["can_resume_pipeline"])

    def test_r6_terminal_clip_snapshot_jumps_to_blocker(self):
        runner, _ = self.register()
        self.clip.write_bytes(b"broken")
        self.job.put("segs", "0", task="dead", file=str(self.clip), cny=1, terminal_failed=True)
        for include_logs in (True, False):
            snapshot = runner.snapshot("job", include_logs=include_logs)
            self.assertFalse(snapshot["can_resume_video"])
            self.assertFalse(snapshot["can_assemble"])
            self.assertEqual(snapshot["blocking_target"], {"kind": "segment", "key_or_number": 1})
            self.assertEqual(snapshot["recovery_action"], "jump_blocker")

    def test_r6_malformed_endpoint_does_not_crash_snapshot(self):
        runner, _ = self.register()
        self.job.put("segs", "0", task="paid", provider="comfyui", comfyui_url="http://[::1:8188")
        for include_logs in (True, False):
            snapshot = runner.snapshot("job", include_logs=include_logs)
            self.assertEqual(len(snapshot["segments"]), 1)
            self.assertIsNone(snapshot["segments"][0]["node_label"])

    def test_r6_prompt_rewrite_does_not_mark_another_blocker_for_a_terminal_clip(self):
        self.script["shots"].append({"start": 8, "end": 16, "action": "Stop."})
        self.clip.write_bytes(b"broken")
        self.job.put("segs", "0", cny=1, task="dead", file=str(self.clip), terminal_failed=True)
        jobs.write_json(self.out / "inputs/prompt-rewrite.json", {"mode": "all", "errors": {"1": "failed"}})
        records, changed, _ = segments.preview_reconciled_prompt_rewrite(
            self.out, self.request, archive_single_except=0, drain_siblings=True
        )
        self.assertFalse(changed)
        self.assertNotIn("1", records)

    def test_r6_unlock_survives_a_log_error_after_state_was_saved(self):
        runner, _ = self.register(status="succeeded", frame_mode="shot")
        self.job.put("frames", "s1-1", prompt="Walk", submission_unknown=True)
        before = runner.snapshot("job")["storyboard"][0]
        old_generation = runner._record_generation.get("job", 0)
        snapshot = runner.snapshot

        def with_unsafe_log(*args, include_logs=True, **kwargs):
            if include_logs:
                raise jobs.JobLogUnsafeError()
            return snapshot(*args, include_logs=False, **kwargs)

        with mock.patch.object(runner, "snapshot", side_effect=with_unsafe_log):
            result = runner.unlock_frame("job", "s1-1", before["unlock_token"])
        self.assertFalse(result["storyboard"][0]["submission_unknown"])
        self.assertGreater(runner._record_generation["job"], old_generation)

    def test_r6_stop_returns_original_cleanup_failure_after_operation_changes(self):
        runner, record = self.register(status="stopping")
        state = jobs.RunState("op")
        runner._run_states["job"] = state

        def snapshot(*args, **kwargs):
            record["operation_id"] = "next"
            state.outcome = jobs.RunOutcome("job", "failed", "op", cleanup_failed=True)
            return {"operation_id": "next"}

        with mock.patch.object(runner, "snapshot", side_effect=snapshot):
            code, response = runner.stop("job", wait_seconds=0)
        self.assertEqual((code, response["operation_id"], response["cleanup_failed"]), (500, "op", True))

    @unittest.skipIf(os.name == "nt", "POSIX worker lock")
    def test_r6_archived_force_delete_tolerates_permission_error_reading_lock(self):
        runner, _ = self.register(status="succeeded")
        lstat = os.lstat

        def inaccessible_lock(path, *args, **kwargs):
            if Path(path) == self.out / "inputs/worker.lock":
                raise PermissionError(errno.EACCES, "cannot traverse archived inputs")
            return lstat(path, *args, **kwargs)

        with mock.patch.object(runner, "_record_owns_live_process", return_value=(False, None)), mock.patch.object(
            os, "lstat", side_effect=inaccessible_lock
        ):
            runner.delete("job", force=True, acknowledge_unsettled=True)
        self.assertNotIn("job", runner.records)

    def test_r6_fresh_segment_acceptance_stashes_billing_across_interruption(self):
        self.job.put("segs", "0", h3="walk", file=None, cny=1.25, coins=5, run_s=7, billing_complete=False)
        with mock.patch.object(film.rh, "submit_with_retry", return_value="new-paid"), mock.patch.object(
            film.rh, "poll", side_effect=InterruptedError
        ), mock.patch.object(
            film, "_video_provider_name", return_value="runninghub"
        ):
            with self.assertRaises(InterruptedError):
                film._generate_segment(self.job, {"aspect": "9:16"}, {"idx": 0, "seconds": 8}, [])
        saved = film.Job(self.out)
        rec = saved.state["segs"]["0"]
        self.assertEqual((rec["prior_cny"], rec["cny"], rec["file"]), (1.25, 1.25, None))
        self.clip.write_bytes(b"uncommitted download")
        with mock.patch.object(film.rh, "poll", return_value={"state": "done", "url": "offline", "cny": 0.25,
                    "coins": 1, "run_seconds": 3}) as poll, mock.patch.object(
            film.http, "download", side_effect=lambda _, out: out.write_bytes(b"clip")
        ), mock.patch.object(media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"tail")):
            rec = film._generate_segment(saved, {}, {"idx": 0}, [])
        poll.assert_called_once_with("new-paid")
        self.assertEqual((rec["cny"], rec["coins"], rec["run_s"], rec["billing_complete"]), (1.5, 6, 10, False))
        self.assertFalse(any(field.startswith("prior_") for field in rec))

    def test_r6_duration_falls_back_only_for_empty_or_na_format_duration(self):
        for reported, expected, count in (("N/A", 8, 2), ("", 8, 2), ("0", 0, 1), ("8", 8, 1), ("nan", 0, 1)):
            with self.subTest(reported=reported), mock.patch.object(
                media.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess(["ffprobe"], 0, stdout=reported),
                    subprocess.CompletedProcess(["ffprobe"], 0, stdout="8"),
                ],
            ) as probe:
                self.assertEqual(media.duration(self.clip), expected)
                self.assertEqual(probe.call_count, count)

    def test_r6_failed_remote_cannot_recover_clip_with_zero_duration(self):
        self.clip.write_bytes(b"bad")
        self.job.put("segs", "0", task="paid", media_task="paid", phase="download")
        with mock.patch.object(film.rh, "poll", return_value={"state": "failed", "error": "expired"}), mock.patch.object(
            media, "duration", return_value=0
        ), mock.patch.object(media, "last_frame", side_effect=lambda _, out: out.write_bytes(b"partial tail")):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                film._generate_segment(self.job, {}, {"idx": 0}, [])
        self.assertTrue(film.Job(self.out).state["segs"]["0"]["terminal_failed"])
        self.assertFalse(self.tail.exists())

    def test_r6_legacy_unbilled_stash_preserves_incomplete_billing_on_terminal_failure(self):
        self.job.put("segs", "0", h3="walk", file=str(self.clip), cny=None)
        with mock.patch.object(film.rh, "submit_with_retry", return_value="t-legacy"), mock.patch.object(
            film.rh, "poll", return_value={"state": "failed", "error": "rejected"}
        ), mock.patch.object(film, "_video_provider_name", return_value="runninghub"):
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                film._generate_segment(self.job, {"aspect": "9:16"}, {"idx": 0, "seconds": 8}, [])
        rec = film.Job(self.out).state["segs"]["0"]
        self.assertTrue(rec["terminal_failed"])
        self.assertIsNone(rec["file"])
        self.assertIs(rec["billing_complete"], False)

    def test_r6_failed_staged_transfer_rejects_missing_revision_or_task(self):
        self.assertFalse(segments.failed_staged_billing_transferred(
            {"unapplied_edit": {}}, {}, {"terminal_failed": True, "cny": 1.25},
        ))
        self.assertFalse(segments.failed_staged_billing_transferred(
            {"terminal_failed": True, "task": None, "billed_task": None},
            {"revision": "rev-new"},
            {"terminal_failed": True, "task": None, "cny": 1.25},
        ))
