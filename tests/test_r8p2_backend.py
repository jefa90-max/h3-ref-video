"""Offline regressions for Run 8 Pass 2."""
import errno
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import colab_runtime, config, control, film, frames, http, media, rh
from scripts import prepare_downgrade
from workbench import inputs, jobs, segments, storyboard
from workbench.i18n import InputError


REVISION = "a" * 32
FRAME_KEY = "s1-1"


class RunEightPassTwo(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.out = self.root / "out"
        self.inputs = self.out / "inputs"
        for name in ("inputs", "frames", "clips", "prompts"):
            (self.out / name).mkdir(parents=True)
        self.job = film.Job(self.out)
        self.job.save()
        self.frame = self.out / "frames/s1-1.png"
        self.clip = self.out / "clips/seg1.mp4"
        self.tail = self.out / "clips/seg1-last.jpg"
        self.frame_edit = self.inputs / "frame-edit.json"
        self.segment_edit = self.inputs / "segment-edit.json"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"output_dir": str(self.out), "kind": "film", "operation": "frame",
                        "film": self.script, "frames": "shot", "demo": False, "lang": "en"}
        jobs.write_json(self.inputs / "film.json", self.script)
        jobs.write_json(self.inputs / "request.json", self.request)

    def register(self, **fields):
        runner = jobs.Jobs(self.root, self.root / "storage")
        self.addCleanup(runner.close)
        record = {"id": "job", "output_dir": str(self.out), "kind": "film", "operation": "frame",
                  "status": "paused", "demo": False, "lang": "en", "state_seeded": True,
                  "has_unsettled_tasks": False, "state_unreadable": False, **fields}
        runner.records["job"] = record
        runner.save(record)
        return runner, record

    def frame_draft(self, **fields):
        pending = {"key": FRAME_KEY, "revision": REVISION, "prompt": "Walk.", **fields}
        jobs.write_json(self.frame_edit, pending)
        return pending

    def segment_draft(self, staged_record, *, revision=REVISION, **fields):
        pending = {"number": 1, "revision": revision, "previous": {}, **fields}
        jobs.write_json(self.segment_edit, pending)
        staged = film.Job(self.inputs / f"segment-{revision}")
        (staged.dir / "clips").mkdir(exist_ok=True)
        if staged_record is not None:
            staged.put("segs", "0", **staged_record)
        request = {**self.request, "operation": "segment", "segment": 1, "segment_revision": revision}
        return request, pending, staged

    def segment_with_staged_clip(self, *, publishing):
        self.clip.write_bytes(b"live clip")
        request, pending, staged = self.segment_draft(
            {"task": "accepted", "cny": 1}, publishing=publishing, generated=True,
            revision=REVISION if publishing else "b" * 32, version=segments.clip_version(self.clip, self.out),
        )
        candidate = staged.dir / "clips" / self.clip.name
        candidate.write_bytes(b"staged clip")
        tail = candidate.with_name(self.tail.name)
        tail.write_bytes(b"staged tail")
        if publishing:
            backup = staged.dir / "previous-seg1.mp4"
            backup.write_bytes(self.clip.read_bytes())
            pending["files"] = {"clips/seg1.mp4": {"previous": str(backup), "next": str(candidate)}}
            jobs.write_json(self.segment_edit, pending)
        return request, candidate, tail

    def one(self):
        spec = importlib.util.spec_from_file_location("run8_p2_cli", Path(__file__).resolve().parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        cli._cmd_one_locked(SimpleNamespace(image=[], check=False), self.out)

    def test_f01_frame_download_validates_then_syncs_before_publication(self):
        events = []
        original_move = control.move_regular_file
        original_sync = control._fsync_fd
        original_open = control.open_safe_regular_file
        opened = {}

        def open_file(root, name, **options):
            fd, info = original_open(root, name, **options)
            opened[fd] = options.get("writable", False)
            return fd, info

        def sync(fd):
            events.append("file")
            if os.name == "nt":
                self.assertTrue(opened.get(fd))
            original_sync(fd)

        def move(source, target):
            events.append("move")
            original_move(source, target)

        status = {"state": "done", "url": "fixture", "cny": 0.1}
        with mock.patch.object(frames, "poll", return_value=status), \
             mock.patch.object(control, "open_safe_regular_file", side_effect=open_file), \
             mock.patch.object(control, "_fsync_fd", side_effect=sync), \
             mock.patch.object(control, "move_regular_file", side_effect=move), \
             mock.patch.object(control, "fsync_directory", side_effect=lambda _: events.append("directory")):
            with mock.patch.object(http, "download", side_effect=lambda _, path: path.write_bytes(b"truncated")):
                with self.assertRaisesRegex(RuntimeError, "Invalid replacement frame"):
                    frames.draw("prompt", [], "9:16", self.frame, task="accepted")
            self.assertFalse(self.frame.exists())
            with mock.patch.object(http, "download", side_effect=lambda _, path: Image.new("RGB", (2, 2)).save(path)):
                for _ in range(2):
                    events.clear()
                    frames.draw("prompt", [], "9:16", self.frame, task="accepted")
                    self.assertEqual(events, ["file", "move", "directory"])

    def test_f02_committed_segment_recovers_missing_tail_without_polling_or_rollback(self):
        self.clip.write_bytes(b"committed")
        self.job.put("segs", "0", revision=REVISION, file=str(self.clip), cny=2)
        request, pending, staged = self.segment_draft({"task": "accepted", "terminal_failed": True}, publishing=True)
        backup = staged.dir / "previous-seg1.mp4"
        backup.write_bytes(b"previous")
        jobs.write_json(self.segment_edit, {**pending, "files": {"clips/seg1.mp4": {"previous": str(backup)}}})
        with mock.patch.object(media, "duration", return_value=8), \
             mock.patch.object(media, "last_frame", side_effect=lambda _, path: path.write_bytes(b"tail")), \
             mock.patch.object(film, "gen_segment", side_effect=AssertionError("committed task was polled")):
            segments.regenerate(request)
        self.assertEqual(self.clip.read_bytes(), b"committed")
        self.assertTrue(json.loads(self.segment_edit.read_bytes())["applied"])

    def test_f03_interrupted_terminal_publication_can_reach_rollback(self):
        self.clip.write_bytes(b"half-published")
        request, pending, _ = self.segment_draft({"task": "accepted", "terminal_failed": True}, publishing=True)
        jobs.write_json(self.segment_edit, {**pending, "files": {"clips/seg1.mp4": {"previous": None}}})
        self.assertTrue(segments.edit_retrievable(request, segments.read_context(request)))
        with mock.patch("shutil.which", return_value="ffmpeg"):
            segments.preflight(request, {})
        with self.assertRaises(InputError):
            segments.regenerate(request)
        self.assertFalse(self.clip.exists())
        self.assertFalse(json.loads(self.segment_edit.read_bytes())["publishing"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and ffprobe are required")
    def test_segment_publish_resume_retries_audio_only_staged_mp4(self):
        request, candidate, tail = self.segment_with_staged_clip(publishing=True)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc",
             "-t", "0.2", "-c:a", "aac", str(candidate)],
            check=True, capture_output=True, timeout=30,
        )
        self.assertGreater(media.duration(candidate), 0)
        self.assertEqual(media.duration(candidate, require_video=True), 0)

        with mock.patch.object(film, "gen_segment", wraps=film.gen_segment) as generate, \
             mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}) as poll, \
             self.assertRaises(RuntimeError):
            segments.regenerate(request)
        generate.assert_called_once()
        self.assertIs(generate.call_args.kwargs["retry_download"], True)
        poll.assert_called_once_with("accepted")
        self.assertFalse(tail.exists())
        self.assertEqual(self.clip.read_bytes(), b"live clip")
        self.assertFalse(json.loads(self.segment_edit.read_bytes()).get("applied"))

    def test_segment_corrupt_duration_repolls_and_rolls_back_expired_publication(self):
        for publishing in (False, True):
            with self.subTest(publishing=publishing):
                request, candidate, tail = self.segment_with_staged_clip(publishing=publishing)
                if publishing:
                    self.clip.write_bytes(b"partially published clip")
                probe_error = subprocess.CalledProcessError(1, "ffprobe", stderr="seg1.mp4: Invalid NAL unit")
                with mock.patch.object(media, "duration", side_effect=probe_error) as probe, \
                     mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}) as poll, \
                     mock.patch.object(film, "gen_segment", wraps=film.gen_segment) as generate:
                    with self.assertRaises(RuntimeError):
                        segments.regenerate(request)
                self.assertEqual(probe.call_args_list, [mock.call(candidate, require_video=True)] * 2)
                generate.assert_called_once()
                self.assertIs(generate.call_args.kwargs["retry_download"], True)
                poll.assert_called_once_with("accepted")
                self.assertFalse(tail.exists())
                self.assertTrue(film.Job(candidate.parent.parent).state["segs"]["0"]["terminal_failed"])
                self.assertEqual(self.clip.read_bytes(), b"live clip")
                self.assertFalse(json.loads(self.segment_edit.read_bytes())["publishing"])

    def test_segment_environmental_duration_error_leaves_staged_media(self):
        for publishing in (False, True):
            with self.subTest(publishing=publishing):
                request, candidate, tail = self.segment_with_staged_clip(publishing=publishing)
                probe_error = subprocess.CalledProcessError(1, "ffprobe", stderr="ffprobe: Permission denied")
                with mock.patch.object(media, "duration", side_effect=probe_error) as probe, \
                     mock.patch.object(film, "gen_segment") as generate, \
                     self.assertRaises(subprocess.CalledProcessError) as raised:
                    segments.regenerate(request)
                self.assertIs(raised.exception, probe_error)
                probe.assert_called_once_with(candidate, require_video=True)
                generate.assert_not_called()
                self.assertEqual(candidate.read_bytes(), b"staged clip")
                self.assertEqual(tail.read_bytes(), b"staged tail")
                self.assertEqual(self.clip.read_bytes(), b"live clip")

    def test_f04_paid_frame_conflicts_with_new_billing_or_metric_types(self):
        for previous, live in (
            ({"cny": 1}, {"cny": True}),
            ({"cny": 1}, {"cny": 1, "prior_cny": 2.0}),
            ({}, {"billing_complete": False}),
            ({"unconfirmed_billing": {"prior_complete": True}}, {"unconfirmed_billing": {"prior_complete": 1}}),
            ({"cny": float("nan")}, {"cny": 0.0}),
            ({"cny": float("nan")}, {"cny": None}),
        ):
            with self.subTest(previous=previous, live=live):
                self.assertTrue(storyboard.frame_edit_conflicts_with_live({"previous": previous, "task": "paid"}, live))
        self.assertFalse(storyboard.frame_edit_conflicts_with_live({"previous": {"cny": 1}, "task": "paid"}, {"cny": 1.0}))
        self.assertFalse(storyboard.frame_edit_conflicts_with_live(
            {"previous": {"cny": float("nan")}, "task": "paid"}, {"cny": float("nan")},
        ))

    def test_f05_delete_translates_input_directory_permission_errors(self):
        runner, _ = self.register()
        stat_path = os.stat
        inputs_dir = self.out / "inputs"

        def deny_inputs_stat(path, *args, **kwargs):
            if path == inputs_dir:
                raise PermissionError(errno.EACCES, "inputs directory is unreadable", path)
            return stat_path(path, *args, **kwargs)

        with mock.patch.object(runner, "_record_owns_live_process", return_value=(False, None)), \
             mock.patch.object(jobs, "_probe_output_dir_state", side_effect=["dir", "unreadable"]) as probe, \
             mock.patch.object(os, "stat", side_effect=deny_inputs_stat) as stat_call:
            with self.assertRaisesRegex(jobs.JobControlStateError, "job_delete_active"):
                runner.delete("job")
            self.assertEqual(probe.call_args_list, [mock.call(self.out), mock.call(inputs_dir)])
            stat_call.assert_any_call(inputs_dir)

    def test_f06_historical_cny_cannot_price_unpriced_output(self):
        for output in ({"file": "frames/s1-1.png"}, {"downloaded": True}):
            with self.subTest(output=output):
                self.assertIs(film._stash_billing({**output, "prior_cny": 1})["prior_billing_complete"], False)

    def test_f07_downgrade_rejects_conflicting_unsubmitted_or_failed_downloaded_frame(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        self.job.put("frames", FRAME_KEY, file=str(self.frame), cny=0.47, billed_edit_revision=REVISION)
        for options in ({}, {"task": "accepted", "task_failed": True, "downloaded": True, "cny": 0.17}):
            with self.subTest(options=options):
                self.frame_draft(previous={"file": str(self.frame), "cny": 0.1}, **options)
                with self.assertRaisesRegex(ValueError, "inputs/frame-edit.json has incomplete billing"):
                    prepare_downgrade._inspect_film(self.out, self.request)

    def test_f08_committed_frame_replay_never_bills_again(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        self.job.put("frames", FRAME_KEY, revision=REVISION, file=str(self.frame), cny=1.5, task="accepted")
        self.frame_draft(downloaded=True, task="accepted", cny=0.5)
        storyboard.regenerate(self.request)
        self.assertEqual(film.Job(self.out).state["frames"][FRAME_KEY]["cny"], 1.5)
        self.assertTrue(json.loads(self.frame_edit.read_bytes())["applied"])

    def test_f09_live_macos_identity_precedes_boottime_heuristic(self):
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix", "getpid": lambda: 2})
        with mock.patch.object(jobs, "os", fake_os), mock.patch.object(jobs, "sys", SimpleNamespace(platform="darwin")), \
             mock.patch.object(jobs, "process_alive", return_value=True), \
             mock.patch.object(jobs, "capture_process_identity", return_value="darwin:100:7"), \
             mock.patch.object(jobs, "_darwin_kernel_start_time", return_value=(300, 0)):
            self.assertFalse(jobs._pid_reused(9, "darwin:100:7"))

    def test_f10_companion_rollback_failure_remains_sticky_on_valid_json(self):
        runner, record = self.register(operation="pipeline")
        jobs.write_json(self.inputs / "request.json", {**self.request, "operation": "pipeline"})
        review = self.inputs / "review.json"
        jobs.write_json(review, {"dirty_segments": []})
        original_write = control.atomic_write_bytes_safe

        def fail_review(path, payload, **options):
            if Path(path) == review:
                raise OSError("rollback write failed")
            return original_write(path, payload, **options)

        with mock.patch.object(control, "atomic_write_bytes_safe", side_effect=fail_review), \
             self.assertRaisesRegex(RuntimeError, "transaction failed"):
            with runner._rollback_companion_files(self.out, record, ("review.json",)):
                review.write_text('{"dirty_segments": [1]}', encoding="utf-8")
                raise RuntimeError("transaction failed")
        runner._persist_settled_summary_fields(record)
        self.assertTrue(runner.snapshot("job", include_logs=False)["state_unreadable"])
        self.assertFalse(record["billing_complete"])
        with self.assertRaises(jobs.DeleteBlockedError):
            runner.delete("job")

    def test_f11_paid_frame_can_retrieve_despite_unrelated_billing_error(self):
        runner, _ = self.register()
        self.frame_draft(previous={}, task="accepted")
        self.job.put("segs", "0", cny=-1)
        snapshot = runner.snapshot("job", include_logs=False)
        self.assertTrue(snapshot["state_unreadable"])
        self.assertEqual(snapshot["recovery_action"], "retrieve_only")
        with mock.patch.object(runner, "launch") as launch, mock.patch("shutil.which", return_value="ffmpeg"):
            runner.resume("job", {"APIMART_API_KEY": "fixture"}, intent="retrieve_only")
        self.assertEqual(launch.call_args.args[1]["operation"], "frame")

    def test_f12_pending_redo_of_paid_segment_blocks_downgrade(self):
        self.clip.write_bytes(b"paid")
        self.tail.write_bytes(b"tail")
        self.job.put("segs", "0", file=str(self.clip), cny=1.0)
        request = {**self.request, "operation": "pipeline", "redo": [1], "reset_applied": False}
        jobs.write_json(self.inputs / "request.json", request)
        with self.assertRaisesRegex(ValueError, "state.json:segs.0 has incomplete billing"):
            prepare_downgrade._inspect_film(self.out, request)

    def test_f13_audio_only_download_never_commits_one_clip(self):
        target = self.out / "clip.mp4"
        jobs.write_json(self.job.file, {"task": "accepted"})

        def probe(args, **options):
            return subprocess.CompletedProcess(args, 0, stdout="" if "-select_streams" in args else "8.0")

        with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": 1, "url": "fixture"}), \
             mock.patch.object(http, "download", side_effect=lambda _, path: path.write_bytes(b"audio-only fixture")), \
             mock.patch.object(media.subprocess, "run", side_effect=probe), \
             mock.patch.object(config, "SUBTITLE_CHECKS_ENABLED", False):
            with self.assertRaisesRegex(RuntimeError, "时长"):
                self.one()
        self.assertFalse(target.exists())

    def test_one_corrupt_duration_in_download_recovery_repolls(self):
        target = self.out / "clip.mp4"
        target.write_bytes(b"corrupt clip")
        jobs.write_json(self.job.file, {
            "task": "accepted", "media_task": "accepted", "phase": "download",
            "cny": 1, "billing_complete": True, "billed_task": "accepted",
        })

        def poll(task):
            self.assertFalse(target.exists())
            return {"state": "done", "cny": 1, "url": "fixture"}

        probe_error = subprocess.CalledProcessError(1, "ffprobe", stderr="clip.mp4: Invalid NAL unit")
        with mock.patch.object(rh, "poll", side_effect=poll) as remote, \
             mock.patch.object(http, "download", side_effect=lambda _, path: path.write_bytes(b"replacement")), \
             mock.patch.object(media, "duration", side_effect=[probe_error, 8]):
            self.one()
        remote.assert_called_once_with("accepted")
        self.assertEqual(target.read_bytes(), b"replacement")
        saved = json.loads(self.job.file.read_bytes())
        self.assertEqual(saved["file"], str(target))
        self.assertEqual(saved["cny"], 1)

    def test_one_corrupt_duration_after_failed_poll_settles_task(self):
        target = self.out / "clip.mp4"
        target.write_bytes(b"corrupt clip")
        jobs.write_json(self.job.file, {"task": "accepted", "media_task": "accepted", "phase": "download"})
        probe_error = subprocess.CalledProcessError(1, "ffprobe", stderr="clip.mp4: Invalid NAL unit")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired", "cny": 1}), \
             mock.patch.object(media, "duration", side_effect=probe_error), self.assertRaises(RuntimeError):
            self.one()
        self.assertFalse(target.exists())
        saved = json.loads(self.job.file.read_bytes())
        self.assertTrue(saved["terminal_failed"])
        self.assertEqual(saved["cny"], 1)
        self.assertIsNone(saved["file"])

    def test_one_corrupt_duration_after_publication_cleans_up_download(self):
        target = self.out / "clip.mp4"
        jobs.write_json(self.job.file, {"task": "accepted"})
        probe_error = subprocess.CalledProcessError(1, "ffprobe", stderr="clip.mp4: Invalid NAL unit")
        with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": 1, "url": "fixture"}), \
             mock.patch.object(http, "download", side_effect=lambda _, path: path.write_bytes(b"corrupt clip")), \
             mock.patch.object(media, "duration", side_effect=probe_error), self.assertRaises(RuntimeError):
            self.one()
        self.assertFalse(target.exists())
        saved = json.loads(self.job.file.read_bytes())
        self.assertEqual(saved["phase"], "download")
        self.assertEqual(saved["cny"], 1)
        self.assertIsNone(saved["file"])

    def test_one_environmental_duration_error_preserves_paid_clip(self):
        target = self.out / "clip.mp4"
        for phase in ("download recovery", "failed poll", "published download"):
            with self.subTest(phase=phase):
                initial = {"task": "accepted"}
                if phase == "published download":
                    target.unlink(missing_ok=True)
                else:
                    target.write_bytes(b"paid clip")
                    initial.update(media_task="accepted", phase="download", cny=1)
                    if phase == "download recovery":
                        initial["billing_complete"] = True
                jobs.write_json(self.job.file, initial)
                finished = {"state": "done", "cny": 1, "url": "fixture"}
                failed = {"state": "failed", "error": "expired", "cny": 1}
                probe_error = subprocess.CalledProcessError(1, "ffprobe", stderr="ffprobe: Permission denied")
                with mock.patch.object(rh, "poll", return_value=failed if phase == "failed poll" else finished) as poll, \
                     mock.patch.object(http, "download", side_effect=lambda _, path: path.write_bytes(b"paid clip")), \
                     mock.patch.object(media, "duration", side_effect=probe_error) as probe, \
                     self.assertRaises(subprocess.CalledProcessError) as raised:
                    self.one()
                self.assertIs(raised.exception, probe_error)
                probe.assert_called_once_with(target, require_video=True)
                self.assertEqual(poll.call_count, 0 if phase == "download recovery" else 1)
                self.assertEqual(target.read_bytes(), b"paid clip")
                saved = json.loads(self.job.file.read_bytes())
                self.assertEqual(saved["cny"], 1)
                self.assertFalse(saved.get("terminal_failed"))

    def test_f14_diagnostic_truncation_does_not_fail_complete_session_query(self):
        manager = colab_runtime.ColabRuntimeManager(self.out)

        def run(*args, raw_line_handler, **options):
            raw_line_handler("fixture session\n")
            return 0, colab_runtime._OUTPUT_TRUNCATED

        session = {"name": "fixture"}
        with mock.patch.object(manager, "_run_command", side_effect=run), \
             mock.patch.object(colab_runtime, "parse_sessions_output", return_value={"named": [session], "orphans": []}):
            result = manager._query_sessions("fixture", "keyring")
        self.assertTrue(result["ok"])
        self.assertEqual(result["named"], [session])

    def test_f15_settlement_keeps_unpriced_live_output_incomplete(self):
        record = {"file": "clips/seg1.mp4", "prior_cny": 1, "phase": "tail"}
        result = film._settled_billing(record, {"cny": 2}, "accepted", resumed=True, segment=True)
        self.assertEqual(result["cny"], 3)
        self.assertFalse(result["billing_complete"])

    def test_f16_terminal_batch_frame_marks_unpriced_local_frame_incomplete(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        self.job.put("frames", FRAME_KEY, task="accepted", prior_cny=1)
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}

        def reject(*args, record, **options):
            record(task_failed=True, error="failed")
            raise RuntimeError("failed")

        with mock.patch.object(frames, "draw", side_effect=reject):
            film.stage_frames(self.job, self.script, planned, pictures, resume_tasks=True, optimize_storyboard=False)
        self.assertFalse(self.job.state["frames"][FRAME_KEY]["billing_complete"])

    def test_f17_terminal_moderation_removes_only_task_bound_clip_and_tail(self):
        self.clip.write_bytes(b"rejected")
        self.tail.write_bytes(b"stale tail")
        self.job.put("segs", "0", task="accepted", media_task="accepted", phase="tail")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "moderation_failed": True}), \
             self.assertRaises(RuntimeError):
            film._generate_segment(self.job, self.script, {"idx": 0}, [], retry_download=True)
        self.assertFalse(self.clip.exists())
        self.assertFalse(self.tail.exists())

    def test_f18_terminal_segment_durably_preserves_failed_poll_metrics(self):
        self.job.put("segs", "0", task="accepted", phase="poll", cny=None, prior_cny=1)
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired", "cny": 2, "coins": 5, "run_seconds": 7}), \
             mock.patch.object(self.job, "save", wraps=self.job.save) as save, self.assertRaises(RuntimeError):
            film._generate_segment(self.job, self.script, {"idx": 0}, [])
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual((saved["cny"], saved["coins"], saved["run_s"]), (3, 5, 7))
        self.assertIsNone(saved["phase"])
        self.assertTrue(save.call_args.kwargs["durable"])

    def test_f19_report_counts_stashed_spend_and_runtime(self):
        self.job.put("segs", "0", prior_cny=3.5, prior_run_s=60)
        with mock.patch.object(media, "duration", return_value=8):
            report = film.report(self.job, self.script, film.plan(self.script["shots"]), "none", self.clip)
        text = report.read_text(encoding="utf-8")
        self.assertIn("¥3.50", text)
        self.assertIn("| ¥3.500 | 60 |", text)

    def test_f20_failed_one_removes_corrupt_task_bound_clip(self):
        target = self.out / "clip.mp4"
        target.write_bytes(b"corrupt")
        jobs.write_json(self.job.file, {"task": "accepted", "media_task": "accepted", "phase": "download"})
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", return_value=0), self.assertRaises(RuntimeError):
            self.one()
        self.assertFalse(target.exists())

    def test_f21_failed_one_preserves_unbound_clip_and_incomplete_billing(self):
        target = self.out / "clip.mp4"
        target.write_bytes(b"previous")
        jobs.write_json(self.job.file, {"task": "accepted", "phase": "poll", "cny": None, "prior_cny": 1})
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), self.assertRaises(RuntimeError):
            self.one()
        self.assertEqual(target.read_bytes(), b"previous")
        self.assertFalse(json.loads(self.job.file.read_bytes())["billing_complete"])

    def test_f22_archived_unsubmitted_draft_is_not_a_billing_transfer(self):
        live = {"cny": 1, "unapplied_edit": {"revision": REVISION, "prompt": "Draft"}}
        pending = {"revision": REVISION, "number": 1, "previous": {"cny": 1}}
        staged = {"cny": 2, "terminal_failed": True, "task": "accepted"}
        self.assertTrue(segments.pending_superseded(live, pending, {}, out=self.out, number=1))
        self.assertFalse(segments.failed_staged_billing_transferred(live, pending, staged))

    def test_f23_segment_edit_is_superseded_by_live_billing_type_drift(self):
        pending = {"revision": REVISION, "previous": {"cny": 1, "coins": 2}}
        live = {"cny": True, "coins": 2}
        self.assertTrue(segments.pending_superseded(live, pending, {}, out=self.out, number=1))

    def test_f24_segment_publication_keeps_invalid_metrics_incomplete(self):
        request, _, staged = self.segment_draft({"file": "clips/seg1.mp4", "cny": 1, "coins": -2,
                                                "unconfirmed_billing": {"prior": {"run_s": True}, "prior_complete": True}},
                                               generated=True)
        for name in (self.clip.name, self.tail.name):
            (staged.dir / "clips" / name).write_bytes(b"candidate")
        with mock.patch.object(media, "duration", return_value=8):
            segments.regenerate(request)
        published = film.Job(self.out).state["segs"]["0"]
        self.assertFalse(published["billing_complete"])
        self.assertFalse(published["unconfirmed_billing"]["prior_complete"])

    def test_f25_continue_prefers_new_single_prompt_over_archived_prompt(self):
        previous = {"zh": "Original", "unapplied_edit": {"prompt_format": "source", "prompt": "Older"}}
        jobs.write_json(self.inputs / "prompt-rewrite.json", {
            "mode": "single", "revision": REVISION,
            "targets": [{"number": 1, "previous": previous, "prompt": "Newest"}],
        })
        records, _, _ = segments.preview_reconciled_prompt_rewrite(
            self.out, base_records={"0": previous}, archive_single_except=0, redo_numbers=[1],
        )
        self.assertEqual(records["0"]["zh"], "Newest")

    def test_f26_batch_local_png_does_not_bypass_apimart_key_gate(self):
        self.job.put("frames", FRAME_KEY, task="accepted")
        Image.new("RGB", (2, 2)).save(self.frame)
        request = {**self.request, "operation": "pipeline", "drain_only": True}
        self.assertFalse(inputs.has_alternate_drain_work(request, [], {}))
        with mock.patch("shutil.which", return_value="ffmpeg"), self.assertRaises(InputError):
            inputs.preflight(request, {})

    def test_f27_large_pid_never_reaches_platform_process_apis(self):
        kernel_probe = mock.Mock(side_effect=OverflowError("PID out of range"))
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix", "kill": kernel_probe,
                                     "killpg": kernel_probe, "getpgrp": lambda: 2})
        with mock.patch.object(jobs, "os", fake_os):
            self.assertFalse(jobs.process_alive(1 << 40))
            self.assertFalse(jobs._posix_group_alive(1 << 40))
        kernel_probe.assert_not_called()

    def test_f28_missing_staged_state_after_paid_attempt_is_incomplete(self):
        self.segment_draft(None, error="provider failed", attempt_error={"task_present": True})
        complete, *_ = jobs._pending_edit_billing(self.out, self.job.state)
        self.assertFalse(complete)

    def test_f29_posix_probes_and_delete_reject_lock_inode_mismatch(self):
        runner, _ = self.register()
        (self.inputs / "worker.lock").touch()
        other = self.inputs / "old.lock"
        other.touch()
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix"})
        fake_fcntl = SimpleNamespace(flock=mock.Mock(), LOCK_EX=2, LOCK_NB=4, LOCK_UN=8)
        with mock.patch.object(jobs, "os", fake_os), mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
             mock.patch.object(control, "open_safe_posix_worker_lock", side_effect=lambda *a, **kw: os.open(other, os.O_RDWR)):
            self.assertEqual(jobs.probe_worker_lock(self.out), "unreadable")
            with mock.patch.object(runner, "_record_owns_live_process", return_value=(False, None)), \
                 self.assertRaises(jobs.JobControlStateError):
                runner.delete("job")

    def test_f30_create_rejects_missing_or_nested_directory_reserved_by_existing_job(self):
        reserved = self.root / "reserved"
        runner, _ = self.register(output_dir=str(reserved))
        for output in (reserved, reserved / "nested"):
            request = {"kind": "one", "demo": True, "prompt": "Walk.", "seconds": 8,
                       "aspect": "9:16", "output_dir": str(output), "images": []}
            with self.subTest(output=output), mock.patch.object(runner, "launch") as launch:
                with self.assertRaises(InputError):
                    runner.create(request, {}, "en")
                launch.assert_not_called()

    def test_f31_strict_frame_state_rejects_null_map_and_invalid_records(self):
        jobs.write_json(self.job.file, {"frames": None})
        with self.assertRaises(OSError):
            storyboard.frame_records(self.request, strict=True)

    def test_f32_storyboard_converts_reference_planner_exit(self):
        with mock.patch.object(film, "refs", side_effect=SystemExit("too many references")):
            with self.assertRaisesRegex(InputError, "film_invalid"):
                storyboard.plan(self.request, check_images=False)

    def test_f33_partial_publication_hides_noncanonical_names_and_malformed_artifacts(self):
        self.clip.write_bytes(b"uncommitted")
        for name in ("clips//seg1.mp4", "./clips/seg1.mp4", "clips/seg1.mp4/."):
            with self.subTest(name=name):
                self.assertFalse(segments.is_safe_artifact_name(name))
        _, pending, _ = self.segment_draft(None, publishing=True, files={"clips/seg1.mp4": None})
        self.assertIsNone(segments.visible_file(self.out, "clips/seg1.mp4", segments.artifact_context(self.out)))
        self.assertTrue(pending["publishing"])

    def test_f34_stop_restores_pid_metadata_after_save_or_thread_failure(self):
        runner, record = self.register(status="interrupted", pid=None, pid_identity="prior")
        with mock.patch.object(jobs, "_recoverable_worker_group", return_value=9), \
             mock.patch.object(jobs, "_has_terminable_workbench_orphan", return_value=False):
            with self.assertRaises(jobs.JobControlStateError):
                runner.stop("job", wait_seconds=0)
        self.assertEqual((record.get("pid"), record.get("pid_identity")), (None, "prior"))
        with mock.patch.object(jobs, "_recoverable_worker_group", return_value=9), \
             mock.patch.object(jobs, "_has_terminable_workbench_orphan", return_value=True), \
             mock.patch.object(runner, "_spawn_orphan_stop_recovery", side_effect=RuntimeError("thread unavailable")):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                runner.stop("job", wait_seconds=0)
        self.assertEqual((record.get("pid"), record.get("pid_identity")), (None, "prior"))

    def test_f35_transient_unreadable_state_does_not_end_unknown_submission_grace(self):
        runner, _ = self.register()
        unknown = [{"state": "submission_unknown"}]
        reads = [(unknown, False), ([], True), ([], False)]
        with mock.patch.object(jobs, "unsettled_tasks", side_effect=reads) as scan, \
             mock.patch.object(jobs, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None)):
            runner._wait_submission_unknown_grace("job", self.out, "film", lambda: True)
        self.assertEqual(scan.call_count, 3)

    def test_f36_dirty_segment_numbers_must_be_positive_nonboolean_integers(self):
        jobs.write_json(self.inputs / "review.json", {"dirty_segments": [True, 0, -1, "2", 2]})
        with self.assertRaises(OSError):
            storyboard.review_state(self.out, strict=True)
        self.assertEqual(storyboard.review_state(self.out)["dirty_segments"], [2])

    def test_c01_oauth_urls_require_google_prefix_and_reject_encoded_secrets(self):
        manager = colab_runtime.ColabRuntimeManager(self.out)
        for url in ("https://example.invalid/anything",
                    "https://accounts.google.com/o/oauth2/auth?state=1%2F%2Ffixture",
                    "https://accounts.google.com/o/oauth2/auth?state=url%3Faccess_token%3Dfixture"):
            with self.subTest(url=url):
                self.assertIsNone(manager._safe_drive_auth_url(url))

    def test_c02_cli_auth_status_rescreens_stale_auth_url(self):
        manager = colab_runtime.ColabRuntimeManager(self.out)
        manager._cli_auth.active_state = "awaiting_cli_auth"
        manager._cli_auth.auth_url = "https://accounts.google.com/o/oauth2/auth?access_token=fixture"
        with mock.patch.object(colab_runtime.shutil, "which", return_value=None), \
             mock.patch.object(colab_runtime, "probe_comfyui", return_value={}):
            self.assertNotIn("access_token=fixture", json.dumps(manager.status({})))

    def test_c03_failed_job_put_cannot_poison_next_accepted_task_write(self):
        self.job.put("frames", FRAME_KEY, task="prior")
        with mock.patch.object(control, "effective_state_json_max_bytes", return_value=256):
            with self.assertRaisesRegex(OSError, "State file exceeds"):
                self.job.put("frames", FRAME_KEY, error="x" * 512)
            self.job.put("frames", "s1-2", task="accepted", durable=True)
        self.assertEqual(self.job.state["frames"], {FRAME_KEY: {"task": "prior"}, "s1-2": {"task": "accepted"}})


if __name__ == "__main__":
    unittest.main()
