"""Offline regressions for Run 7 Pass 2 paid media recovery."""

from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import config, control, film, frames, http, media, rh
from scripts import prepare_downgrade
from workbench import jobs, segments, storyboard
from workbench.inputs import InputError


class PaidMediaRecoveryTests(unittest.TestCase):
    def symlink_or_skip(self, link, target):
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Cannot create symlink: {exc}")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name).resolve()
        for name in ("inputs", "clips", "frames"):
            (self.out / name).mkdir()
        self.job = film.Job(self.out)
        self.clip = self.out / "clips/seg1.mp4"
        self.frame_edit = self.out / "inputs/frame-edit.json"
        self.script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"kind": "film", "output_dir": str(self.out), "operation": "frames",
                        "demo": False, "lang": "en", "frames": "shot", "film": self.script}

    def backup(self, prefix, *, pending=None, committed=None, clip=False):
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=self.clip.parent))
        if pending is not None:
            (path / ".pending").write_text(pending, encoding="utf-8", newline="\n")
        if committed is not None:
            (path / ".committed").write_text(committed, encoding="utf-8", newline="\n")
        if clip:
            (path / self.clip.name).write_bytes(b"old clip")
        return path

    def runner(self, **fields):
        request = {**self.request, **fields}
        jobs.write_json(self.out / "inputs/request.json", request)
        jobs.write_json(self.out / "inputs/film.json", self.script)
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        record = {key: request[key] for key in ("kind", "demo", "lang", "operation", "output_dir")}
        record.update(id="job", status="paused", created_at="2026-12-06T00:00:00+0000",
                      has_unsettled_tasks=False, state_unreadable=False)
        runner.records["job"] = record
        runner.save(record)
        return runner

    def stage_frames(self):
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}
        return film.stage_frames(self.job, self.script, planned, pictures, optimize_storyboard=False)

    def generate(self):
        return film._generate_segment(self.job, self.script, {"idx": 0, "seconds": 8}, [], reference_paths=[])

    def one(self):
        spec = importlib.util.spec_from_file_location("h3_cli_r7p2", Path(__file__).parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        cli._cmd_one_locked(SimpleNamespace(image=[], seed=1, seconds=8, aspect="9:16", check=False), self.out)

    def test_invalid_paid_segment_metrics_are_unreadable(self):
        for metric in ("coins", "run_s"):
            for value in (-5, True, False, float("nan"), float("inf"), "1"):
                with self.subTest(metric=metric, value=value):
                    self.assertFalse(jobs._record_billing_complete({"cny": 1, metric: value}, segment=True))
            for value in (None, 0, 1.5):
                with self.subTest(metric=metric, value=value):
                    self.assertTrue(jobs._record_billing_complete({"cny": 1, metric: value}, segment=True))

    def test_invalid_paid_metrics_block_deletion_and_downgrade(self):
        runner = self.runner(operation="pipeline")
        self.clip.write_bytes(b"settled clip")
        for metric in ("run_s", "coins"):
            with self.subTest(metric=metric):
                jobs.write_json(self.job.file, {
                    "segs": {"0": {"task": "paid", "file": str(self.clip), "cny": 1, metric: -5}},
                })
                with self.subTest(gate="unsettled"):
                    self.assertEqual(jobs.unsettled_tasks(self.out, "film"), ([], True))
                with self.subTest(gate="downgrade"):
                    self.assertTrue(prepare_downgrade.prepare_downgrade(runner.storage, dry_run=True)[2])
                with self.subTest(gate="summary"):
                    self.assertFalse(runner.snapshot("job")["billing_complete"])
                    self.assertFalse(runner._compute_disk_summary(runner.records["job"])["billing_complete"])
                with self.subTest(gate="delete"):
                    with self.assertRaises(jobs.DeleteBlockedError):
                        runner.delete("job")

    def test_invalid_staged_coins_block_pending_edit_billing(self):
        edit = {"revision": "edit", "number": 1, "previous": {}}
        jobs.write_json(self.out / "inputs/segment-edit.json", edit)
        staged = film.Job(self.out / "inputs/segment-edit")
        staged.put("segs", "0", cny=1, coins=-5)
        self.assertFalse(jobs._pending_edit_billing(self.out, {"segs": {}})[0])

    def test_unreadable_staged_edit_preserves_paid_attempt_evidence(self):
        edit_path = self.out / "inputs/segment-edit.json"
        staged = self.out / "inputs/segment-edit/state.json"
        staged.parent.mkdir()
        staged.write_text("{invalid", encoding="utf-8")
        jobs.write_json(edit_path, {"revision": "edit", "number": 1, "phase": "generation",
                                    "attempt_error": {"task_present": True, "side_effects": "unknown"}})
        request = {**self.request, "segment_revision": "edit"}
        original = RuntimeError("paid segment interrupted")
        with mock.patch.object(segments, "_regenerate", side_effect=original), self.assertRaises(RuntimeError):
            segments.regenerate(request)
        attempt = json.loads(edit_path.read_text(encoding="utf-8"))["attempt_error"]
        self.assertEqual((attempt["phase"], attempt["task_present"], attempt["side_effects"],
                          attempt["recovery"]["action"]), ("generation", True, "unknown", "manual_check"))
        staged.unlink()
        self.assertTrue(jobs.unsettled_tasks(self.out, "film")[1])

    def test_attempt_error_write_failure_keeps_original_exception(self):
        jobs.write_json(self.out / "inputs/segment-edit.json", {"revision": "edit", "number": 1})
        original = RuntimeError("original segment failure")
        warnings = io.StringIO()
        with mock.patch.object(segments, "_regenerate", side_effect=original), \
             mock.patch.object(segments, "write_json", side_effect=OSError("disk full")), redirect_stderr(warnings):
            with self.assertRaisesRegex(RuntimeError, "original segment failure") as raised:
                segments.regenerate({**self.request, "segment_revision": "edit"})
        self.assertIs(raised.exception, original)
        self.assertIn("disk full", warnings.getvalue())

    def test_legacy_download_remains_owned_if_post_publication_save_is_interrupted(self):
        for kind, clip in (("film", self.clip), ("one", self.out / "clip.mp4")):
            with self.subTest(kind=kind):
                legacy = {"task": "paid", "h3": "prompt", "file": None}
                clip.write_bytes(b"old clip")
                jobs.write_json(self.job.file, {"segs": {"0": legacy}, "frames": {}} if kind == "film" else legacy)
                save = control.atomic_write_text_safe

                def interrupt_after_publication(path, payload, **kwargs):
                    if path == self.job.file and clip.exists() and clip.read_bytes() == b"new paid clip":
                        raise OSError("post-publication crash")
                    return save(path, payload, **kwargs)

                def generate():
                    if kind == "one":
                        self.one()
                    else:
                        self.job = film.Job(self.out)
                        self.generate()

                done = {"state": "done", "cny": 2, "url": "fixture"}
                with mock.patch.object(rh, "poll", return_value=done), \
                     mock.patch.object(http, "download", side_effect=lambda _, target: target.write_bytes(b"new paid clip")), \
                     mock.patch.object(media, "duration", return_value=8), \
                     mock.patch.object(control, "atomic_write_text_safe", side_effect=interrupt_after_publication), \
                     self.assertRaisesRegex(OSError, "post-publication crash"):
                    generate()
                self.assertEqual(clip.read_bytes(), b"new paid clip")
                expired = {"state": "failed", "error": "expired"}
                with mock.patch.object(rh, "poll", return_value=expired), \
                     mock.patch.object(media, "duration", return_value=8), \
                     mock.patch.object(media, "last_frame", side_effect=lambda _, tail: tail.write_bytes(b"new tail")):
                    try:
                        generate()
                    except RuntimeError as exc:
                        self.fail(f"Published paid {kind} clip was rejected on recovery: {exc}")
                saved = json.loads(self.job.file.read_text(encoding="utf-8"))
                record = saved["segs"]["0"] if kind == "film" else saved
                self.assertFalse(record.get("terminal_failed"))
                self.assertEqual(record["file"], str(clip))
                self.assertEqual(clip.read_bytes(), b"new paid clip")
                self.assertEqual(list(clip.parent.glob(".submit-*")), [])

    def test_legacy_task_expiry_after_download_failure_does_not_adopt_old_clip(self):
        for kind, clip in (("film", self.clip), ("one", self.out / "clip.mp4")):
            with self.subTest(kind=kind):
                legacy = {"task": "paid", "h3": "prompt", "file": None}
                clip.write_bytes(b"old clip")
                jobs.write_json(self.job.file, {"segs": {"0": legacy}, "frames": {}} if kind == "film" else legacy)
                self.job = film.Job(self.out)
                generate = self.generate if kind == "film" else self.one
                with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": 2, "url": "fixture"}), \
                     mock.patch.object(http, "download", side_effect=OSError("download interrupted")), \
                     self.assertRaisesRegex(OSError, "download interrupted"):
                    generate()
                self.job = film.Job(self.out)
                with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
                     mock.patch.object(media, "duration", return_value=8) as probe, \
                     self.assertRaises(RuntimeError):
                    generate()
                probe.assert_not_called()
                record = film.Job(self.out).state
                if kind == "film":
                    record = record["segs"]["0"]
                self.assertTrue(record["terminal_failed"])
                self.assertEqual(clip.read_bytes(), b"old clip")

    def test_interruption_after_binding_cannot_adopt_backed_up_old_media(self):
        for kind, clip in (("film", self.clip), ("one", self.out / "clip.mp4")):
            with self.subTest(kind=kind):
                legacy = {"task": "paid", "h3": "prompt", "file": None}
                clip.write_bytes(b"old clip")
                jobs.write_json(self.job.file, {"segs": {"0": legacy}, "frames": {}} if kind == "film" else legacy)
                self.job = film.Job(self.out)
                generate = self.generate if kind == "film" else self.one
                with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": 2, "url": "fixture"}), \
                     mock.patch.object(http, "download", side_effect=lambda _, target: target.write_bytes(b"new paid clip")), \
                     mock.patch.object(control, "publish_staged_regular_file", side_effect=OSError("before rename")), \
                     self.assertRaisesRegex(OSError, "before rename"):
                    generate()
                self.assertFalse(clip.exists())
                backup, = clip.parent.glob(".submit-*")
                self.assertEqual((backup / clip.name).read_bytes(), b"old clip")
                self.job = film.Job(self.out)
                saved = self.job.state["segs"]["0"] if kind == "film" else self.job.state
                self.assertEqual((saved["phase"], saved["media_task"]), ("download", "paid"))
                inspect = prepare_downgrade._inspect_film if kind == "film" else prepare_downgrade._inspect_one
                with self.assertRaisesRegex(ValueError, "Media remains in submission backup"):
                    inspect(self.out, {"status": "paused"})
                with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
                     mock.patch.object(media, "duration", return_value=8) as probe, \
                     self.assertRaisesRegex(RuntimeError, "TERMINAL_FAILED"):
                    generate()
                probe.assert_not_called()
                self.assertEqual((backup / clip.name).read_bytes(), b"old clip")

    def test_empty_apimart_poll_preserves_local_publication_on_expiry(self):
        target = self.out / "frames/s1-1.png"
        Image.new("RGB", (1, 1), "green").save(target)
        png = target.read_bytes()
        for verified in (True, False):
            with self.subTest(verified=verified):
                recorded = {}
                with mock.patch.object(frames.config, "apimart_key", return_value="test"), \
                     mock.patch.object(frames.http, "request", side_effect=[{}, {"_http_status": 404}]), \
                     mock.patch.object(frames.time, "sleep"):
                    try:
                        result = frames.draw("prompt", [], "9:16", target, record=recorded.update,
                                             task="paid", published=True, verified_publication=verified)
                    except RuntimeError as exc:
                        self.fail(f"Local frame was rejected on expiry: {exc}")
                self.assertIsNone(result)
                self.assertIs(recorded["task_failed"], False)
                self.assertEqual(target.read_bytes(), png)

    def test_downgrade_refuses_unknown_segment_submissions_without_changes(self):
        runner = self.runner(operation="pipeline")
        record = runner.records["job"]
        (runner.storage / "server.lock").touch()
        unknown = {"file": None, "submission_unknown": True}
        for staged in (False, True):
            with self.subTest(staged=staged):
                self.job.state["segs"] = {} if staged else {"0": unknown}
                self.job.save()
                if staged:
                    jobs.write_json(self.out / "inputs/segment-edit.json",
                                    {"revision": "edit", "number": 1, "previous": {}})
                    film.Job(self.out / "inputs/segment-edit").put("segs", "0", **unknown)
                before = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}
                with self.subTest(gate="inspect"):
                    with self.assertRaisesRegex(ValueError, "unknown submission"):
                        prepare_downgrade._inspect_film(self.out, record)
                with self.subTest(gate="prepare"):
                    count, ids, blockers = prepare_downgrade.prepare_downgrade(runner.storage)
                    self.assertEqual((count, ids), (0, []))
                    self.assertRegex(str(blockers), "unknown submission")
                    self.assertEqual({p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}, before)

    def test_bounded_report_redacts_overlapping_credentials(self):
        report = self.out / "report.txt"
        cases = (
            (b"before KEYendABCDEFGHIJKLMNOPQRSTUVWXYZ after", (b"KEYend", b"dABCDEFGHIJKLMNOPQRSTUVWXYZ"),
             64, "before [REDACTED] after"),
            (b"before 123456789 after", (b"1234", b"4567", b"789"), 64, "before [REDACTED] after"),
            (b"abcdefghijklmnopqrst KEYendSECRETtail", (b"KEYend", b"dSECRETtail"),
             35, "abcdefghijklmnopqrst [REDACTED]"),
        )
        for content, redactions, budget, expected in cases:
            with self.subTest(redactions=redactions, budget=budget):
                report.write_bytes(content)
                self.assertEqual(control.safe_read_text_bounded(report, redactions=redactions, max_bytes=budget),
                                 expected)

    def test_c01_old_submit_media_survives_recovery_without_replacement(self):
        backup = self.backup(".submit-", committed="h3-submit\n", clip=True)
        os.utime(backup / ".committed", (0, 0))
        self.job.put("segs", "0", task="paid", terminal_failed=True)
        film._recover_segment_submit_backups(self.out)
        self.assertTrue((backup / self.clip.name).is_file())

    def test_c01_only_startup_recovery_prunes_empty_backups(self):
        empty = self.backup(".submit-")
        committed = self.backup(".submit-", committed="h3-submit\n")
        redo = self.backup(".redo-")
        film._recover_segment_submit_backups(self.out, "0")
        self.assertTrue(empty.is_dir())
        self.assertTrue(committed.is_dir())
        film._recover_segment_submit_backups(self.out)
        film._recover_redo_backups(self.out, self.job.file)
        self.assertEqual(list(self.clip.parent.iterdir()), [])

    def test_c01_verified_clip_retires_pending_submit_media(self):
        backup = self.backup(".submit-", pending="h3-submit-pending\n0\n", clip=True)
        self.clip.write_bytes(b"new clip")
        film._retire_submit_backups(self.clip, key="0", duration=8)
        self.assertFalse(backup.exists())

    def test_c01_probe_timeout_preserves_backup_after_completion(self):
        backup = self.backup(".submit-", committed="h3-submit\n", clip=True)
        self.clip.write_bytes(b"new clip")
        with mock.patch.object(media, "duration", side_effect=subprocess.TimeoutExpired("probe", 1)):
            try:
                film._retire_submit_backups(self.clip, key="0")
            except subprocess.TimeoutExpired:
                self.fail("cleanup timeout escaped the completed segment")
        self.assertTrue(backup.is_dir())

    def test_c01_segment_edit_publication_retires_previous_submit_backup(self):
        backup = self.backup(".submit-", pending="h3-submit-pending\n0\n", clip=True)
        staged = film.Job(self.out / "inputs/segment-edit")
        (staged.dir / "clips").mkdir()
        candidate = staged.dir / "clips/seg1.mp4"
        candidate.write_bytes(b"verified replacement")
        (staged.dir / "clips/seg1-last.jpg").write_bytes(b"tail")
        staged.put("segs", "0", file=str(candidate), cny=2, task="replacement")
        request = {**self.request, "operation": "segment", "segment": 1, "segment_revision": "edit"}
        jobs.write_json(self.out / "inputs/segment-edit.json",
                        {"revision": "edit", "number": 1, "generated": True, "previous": {}})
        with mock.patch.object(media, "duration", return_value=8):
            segments.regenerate(request)
        self.assertEqual(self.clip.read_bytes(), b"verified replacement")
        self.assertFalse(backup.exists())

    def test_c02_frame_download_failure_preserves_confirmed_cost(self):
        self.job.put("frames", "s1-1", task="paid")
        with mock.patch.object(frames, "poll", return_value={"state": "done", "cny": 2, "url": "fixture"}), \
             mock.patch.object(http, "download", side_effect=OSError("CDN unavailable")):
            self.stage_frames()
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertEqual((saved.get("cny"), saved.get("billed_task"), saved.get("file", "absent")), (2, "paid", None))

    def test_c02_unknown_frame_cost_survives_done_but_not_failed_poll(self):
        for state in ("done", "failed"):
            with self.subTest(state=state):
                self.job.state["frames"] = {}
                self.job.put("frames", "s1-1", task="paid")
                with mock.patch.object(frames, "poll", return_value={"state": state, "url": "fixture"}), \
                     mock.patch.object(http, "download", side_effect=OSError("CDN unavailable")):
                    self.stage_frames()
                saved = film.Job(self.out).state["frames"]["s1-1"]
                self.assertIs(saved.get("billing_complete", True), state == "failed")
                self.assertIsNone(saved.get("billed_task"))

    def test_c02_segment_download_failure_preserves_confirmed_cost(self):
        self.job.put("segs", "0", task="paid", phase="poll")
        status = {"state": "done", "cny": 2, "coins": 3, "run_seconds": 4, "url": "fixture"}
        with mock.patch.object(rh, "poll", return_value=status), \
             mock.patch.object(http, "download", side_effect=OSError("CDN unavailable")), \
             self.assertRaisesRegex(OSError, "CDN"):
            self.generate()
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual((saved.get("cny"), saved.get("run_s"), saved.get("file", "absent")), (2, 4, None))

    def test_c02_failed_segment_rescue_preserves_provider_metrics(self):
        self.clip.write_bytes(b"downloaded clip")
        self.job.put("segs", "0", task="paid", media_task="paid", phase="download", file=None)
        status = {"state": "failed", "cny": 2, "coins": 3, "run_seconds": 4}
        with mock.patch.object(rh, "poll", return_value=status), \
             mock.patch.object(media, "duration", return_value=8), mock.patch.object(media, "last_frame"):
            self.generate()
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual((saved["cny"], saved["coins"], saved["run_s"], saved["billing_complete"]), (2, 3, 4, False))

    def test_c03_single_clip_binds_paid_media_before_duration_probe(self):
        path = self.out / "clip.mp4"
        jobs.write_json(self.job.file, {"h3": "prompt", "task": "paid"})
        status = {"state": "done", "cny": 2, "url": "fixture"}
        at_download = []

        def download(_, target):
            at_download.append(json.loads(self.job.file.read_text()))
            target.write_bytes(b"clip")

        with mock.patch.object(rh, "poll", return_value=status), \
             mock.patch.object(http, "download", side_effect=download), \
             mock.patch.object(media, "duration", side_effect=OSError("probe interrupted")), \
             self.assertRaisesRegex(OSError, "probe interrupted"):
            self.one()
        self.assertTrue(path.exists())
        with self.subTest(stage="before download"):
            self.assertEqual((at_download[0].get("cny"), at_download[0].get("file", "absent")), (2, None))
        with self.subTest(stage="before duration probe"):
            self.assertEqual(json.loads(self.job.file.read_text()).get("media_task"), "paid")

    def test_c04_same_task_settlement_is_idempotent_on_first_run(self):
        cost = {"cny": 3, "coins": 2, "run_s": 4}
        first = film._settled_billing({}, cost, "paid", resumed=False, segment=True)
        again = film._settled_billing(first, cost, "paid", resumed=False, segment=True)
        self.assertEqual(again, first)

    def test_c04_unknown_cost_never_stamps_billed_task(self):
        unknown = film._settled_billing({}, {"cny": None, "billing_complete": False}, "paid", resumed=True)
        self.assertIsNone(unknown.get("billed_task"))

    def test_c04_legacy_unknown_task_accepts_late_cost(self):
        old = {"file": "clip.mp4", "cny": None, "billing_complete": False, "billed_task": "paid"}
        late = film._settled_billing(old, {"cny": 3}, "paid", resumed=True)
        self.assertEqual((late["cny"], late["billing_complete"]), (3, True))

    def test_c04_late_cost_keeps_prior_unbilled_media_incomplete(self):
        old = {"file": None, "cny": None, "billing_complete": False, "prior_billing_complete": False}
        first = film._settled_billing(old, {"cny": None, "coins": 2, "billing_complete": False},
                                     "paid", resumed=True, segment=True)
        late = film._settled_billing({**first, "file": "clip.mp4"}, {"cny": 3, "coins": 2},
                                    "paid", resumed=True, segment=True)
        self.assertEqual((late["cny"], late["coins"], late["billing_complete"]), (3, 2, False))

    def test_c05_downgrade_rejects_paid_clipless_single_clip(self):
        jobs.write_json(self.job.file, {"task": "paid", "cny": 2, "h3": "prompt"})
        with self.assertRaises(ValueError):
            prepare_downgrade._inspect_one(self.out, {})

    def test_c06_drain_environment_zero_rejects_conflicting_request(self):
        path = self.out / "inputs/request.json"
        for name, field in (("H3_DRAIN_ONLY", "drain_only"),
                            ("H3_WORKBENCH_DRAIN_NO_ASSEMBLE", "drain_no_assemble")):
            for value in (True, "0"):
                with self.subTest(field=field, value=value):
                    jobs.write_json(path, {field: value})
                    with self.assertRaisesRegex(ValueError, name):
                        control.load_worker_request(path, env={name: "0"})

    def test_c07_downgrade_rejects_unapplied_predownload_frame_cost(self):
        self.job.save()
        jobs.write_json(self.frame_edit, {"key": "s1-1", "revision": "edit", "previous": {}, "task": "paid",
                                          "error": "download failed", "cny": 2})
        with self.assertRaisesRegex(ValueError, "inputs/frame-edit.json"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks unavailable")
    def test_c08_save_never_writes_through_preexisting_state_tmp(self):
        other = self.out / "other.json"
        other.write_text("original")
        self.symlink_or_skip(self.job.file.with_suffix(".tmp"), other)
        self.job.save()
        self.assertEqual(other.read_text(), "original")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks unavailable")
    def test_c08_job_refuses_symlinked_state(self):
        other = self.out / "other.json"
        jobs.write_json(other, {"frames": {}, "segs": {}})
        self.symlink_or_skip(self.job.file, other)
        with self.assertRaises(OSError):
            film.Job(self.out)

    def test_c08_frame_admission_saves_require_directory_sync(self):
        def submit(_, __, ___, *, before_submit):
            before_submit()
            return "paid"

        with mock.patch.object(frames, "submit", side_effect=submit), \
             mock.patch.object(frames, "poll", side_effect=RuntimeError("poll interrupted")), \
             mock.patch.object(control, "fsync_directory", wraps=control.fsync_directory) as sync:
            self.stage_frames()
        self.assertGreaterEqual(sum(call.args == (self.out,) for call in sync.call_args_list), 2)

    def test_c09_accepted_segment_id_survives_a_state_save_failure_in_diagnostics(self):
        self.job.put("segs", "0", h3="prompt")

        def submit(*args, record_submission, **kwargs):
            record_submission(True)
            return "accepted-fixture"

        original_save = self.job.save

        def save(**kwargs):
            if (self.job.state["segs"].get("0") or {}).get("task"):
                raise OSError("disk full")
            original_save(**kwargs)

        stderr = io.StringIO()
        with mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}), \
             mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", side_effect=submit), \
             mock.patch.object(self.job, "save", side_effect=save), redirect_stderr(stderr), \
             self.assertRaisesRegex(OSError, "disk full"):
            self.generate()
        self.assertIn("accepted-fixture", stderr.getvalue())

    def test_c09_accepted_single_clip_id_survives_a_state_save_failure_in_diagnostics(self):
        jobs.write_json(self.job.file, {"h3": "prompt"})
        write_state = control.atomic_write_text_safe

        def submit(*args, record_submission, **kwargs):
            record_submission(True)
            return "accepted-fixture"

        def save(path, payload):
            if path == self.job.file and json.loads(payload).get("task"):
                raise OSError("disk full")
            write_state(path, payload)

        stderr = io.StringIO()
        with mock.patch.object(config, "video_settings", return_value={"provider": "runninghub"}), \
             mock.patch.object(rh, "graph"), mock.patch.object(rh, "submit_with_retry", side_effect=submit), \
             mock.patch.object(control, "atomic_write_text_safe", side_effect=save), redirect_stderr(stderr), \
             self.assertRaisesRegex(OSError, "disk full"):
            self.one()
        self.assertIn("accepted-fixture", stderr.getvalue())
        self.assertTrue(json.loads(self.job.file.read_text())["submission_unknown"])

    def test_c10_redo_finishes_committed_marker_transition(self):
        backup = self.backup(".redo-", pending="pending", committed="h3-redo\n", clip=True)
        film._recover_redo_backups(self.out, self.job.file)
        self.assertFalse((backup / ".pending").exists())
        self.assertTrue((backup / self.clip.name).exists())

    def test_c10_deep_redo_marker_is_preserved_without_crashing(self):
        backup = self.backup(".redo-", pending="[" * 2000 + "]" * 2000, clip=True)
        decoder = SimpleNamespace(loads=mock.Mock(side_effect=RecursionError("nested redo marker")))
        with mock.patch.object(film, "json", decoder):
            try:
                film._recover_redo_backups(self.out, self.job.file)
            except RecursionError:
                self.fail("over-nested redo marker escaped recovery")
        decoder.loads.assert_called_once()
        self.assertTrue((backup / ".pending").is_file())

    def test_c11_redo_does_not_commit_after_unrelated_segment_change(self):
        before = film._redo_state_token({"segs": {"0": {"cny": 1}}}, ["0"])
        after = film._redo_state_token({"segs": {"0": {"cny": 1, "file": None}}}, ["0"])
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                marker = {"v": 2, "before": before, "keys": ["0"]}
                if not legacy:
                    marker["after"] = after
                backup = self.backup(".redo-", pending=json.dumps(marker), clip=True)
                self.job.put("segs", "0", cny=1, error="unrelated")
                film._recover_redo_backups(self.out, self.job.file)
                self.assertTrue((backup / ".pending").is_file())
                self.assertFalse((backup / ".committed").exists())

    def test_c11_reconciliation_recovers_redo_before_mutating_segment_state(self):
        self.job.put("segs", "0", cny=1)
        before = film._redo_state_token(self.job.state, ["0"])
        backup = self.backup(".redo-", pending=json.dumps({"v": 2, "before": before, "keys": ["0"]}), clip=True)
        segments.reconcile_pending_segment(self.out)
        self.assertTrue(self.clip.is_file())
        self.assertFalse(backup.exists())

    def test_c11_redo_commits_when_current_state_matches_after_digest(self):
        before = film._redo_state_token({"segs": {"0": {"cny": 1}}}, ["0"])
        self.job.put("segs", "0", cny=1, file=None)
        after = film._redo_state_token(self.job.state, ["0"])
        backup = self.backup(".redo-", pending=json.dumps({"v": 2, "before": before, "after": after, "keys": ["0"]}), clip=True)
        self.assertNotEqual(before, after)
        legacy = self.backup(".redo-", pending=json.dumps({"v": 2, "before": before, "keys": ["0"]}), clip=True)
        film._recover_redo_backups(self.out, self.job.file)
        self.assertTrue((backup / ".committed").is_file())
        self.assertTrue((legacy / ".pending").is_file())

    def frame_pending(self, **fields):
        pending = {"key": "s1-2", "revision": "edit", "prompt": "frame prompt", "previous": {}, **fields}
        jobs.write_json(self.frame_edit, pending)
        return pending

    def test_c12_imageless_frame_retry_does_not_backup_published_replacement(self):
        pending = self.frame_pending(downloaded=True, cny=2)
        target = self.out / "frames/s1-2.png"
        staged = self.out / "inputs/frame-edit.png"
        staged.write_bytes(b"new frame")
        description = {"key": pending["key"], "segment": 1, "path": target}
        real_unlink = control.safe_unlink_child

        def crash_after_publish(parent, name, **kwargs):
            if parent / name == staged:
                raise OSError("crash after publication")
            return real_unlink(parent, name, **kwargs)

        with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])):
            with mock.patch.object(control, "safe_unlink_child", side_effect=crash_after_publish), \
                 self.assertRaisesRegex(OSError, "crash"):
                storyboard.regenerate(self.request)
            storyboard.regenerate(self.request)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-2"]["billing_complete"], True)
        self.assertFalse((self.out / "inputs/previous-frame-edit.png").exists())

    def retrieve_frames(self, runner):
        snapshot = {"storyboard": [{"key": "s1-1", "task_pending": True}], "segments": [], "review": {}}
        with mock.patch.object(runner, "snapshot", return_value=snapshot), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"):
            runner.resume("job", {}, intent="retrieve_only")

    def test_c13_retrieve_flushes_failed_staged_frame_before_launch(self):
        self.job.put("frames", "s1-1", task="active")
        for failure in ({"task_failed": True}, {"moderation_error": "rejected"}):
            with self.subTest(failure=failure):
                runner = self.runner()
                self.frame_pending(**failure)
                (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
                try:
                    self.retrieve_frames(runner)
                except InputError as exc:
                    self.fail(f"failed frame cannot drain: {exc}")
                self.assertFalse(self.frame_edit.exists())
                self.assertIs(film.Job(self.out).state["frames"]["s1-2"]["billing_complete"], False)

    def test_c14_taskless_staged_frame_cannot_submit_or_offer_edit(self):
        self.frame_pending()
        (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
        with self.subTest(entry="availability"):
            self.assertFalse(storyboard.can_edit_frames(self.request, "succeeded"))
        description = {"key": "s1-2", "path": self.out / "frames/s1-2.png", "segment": 1, "references": [],
                       "reference_paths": []}
        with self.subTest(entry="regeneration"), \
             mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
             mock.patch.object(frames, "draw", return_value=2) as draw:
            try:
                storyboard.regenerate(self.request)
            except InputError as exc:
                self.assertEqual(exc.key, "frame_operation")
            else:
                self.fail("regeneration accepted the taskless staged PNG")
            draw.assert_not_called()

    def test_c14_recovery_action_identifies_staged_frame_blocker(self):
        runner = self.runner()
        pending = self.frame_pending(submission_unlocked=True)
        (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
        result = {"storyboard": [{"key": "s1-1", "task_pending": True}]}
        action, target = runner._compute_recovery_action(runner.records["job"], result, self.request, {}, pending)
        self.assertEqual((action, target), ("jump_blocker", {"kind": "frame", "key_or_number": "s1-2"}))

    def test_c15_scan_recognizes_taskless_staged_png_and_invalid_revision(self):
        self.frame_pending()
        (self.out / "inputs/frame-edit.png").write_bytes(b"staged frame")
        blocking, unreadable, _ = jobs._scan_unsettled_tasks(self.out, "film")
        self.assertFalse(unreadable)
        with self.subTest(frame="staged"):
            self.assertEqual([(item["kind"], item["state"]) for item in blocking], [("frame_edit", "downloaded")])
        with self.subTest(frame="invalid revision"):
            self.frame_pending(revision="../bad")
            self.assertTrue(jobs._scan_unsettled_tasks(self.out, "film")[1])

    def test_c16_failed_media_symlinks_mark_billing_incomplete(self):
        source = self.out / "old-media"
        source.write_bytes(b"media")
        self.symlink_or_skip(self.out / "frames/s1-2.png", source)
        pending = self.frame_pending(task="failed", cny=2)
        storyboard.save_frame_failure(self.request, pending, "failed", None)
        saved = film.Job(self.out).state["frames"]["s1-2"]
        with self.subTest(media="live frame"):
            self.assertIs(saved["billing_complete"], False)
        staged = self.out / "inputs/segment-edit/clips"
        staged.mkdir(parents=True)
        self.symlink_or_skip(staged / self.clip.name, source)
        live = {}
        with self.subTest(media="staged segment"):
            self.assertTrue(segments._transfer_failed_staged_billing(
                live, {"number": 1, "revision": "edit"}, {"terminal_failed": True}, out=self.out))
            self.assertIs(live["billing_complete"], False)

    def test_c17_staged_cost_or_clip_locks_segment_edit(self):
        staged = film.Job(self.out / "inputs/segment-edit")
        pending = {"number": 1, "revision": "edit"}
        edit_file = self.out / "inputs/segment-edit.json"
        jobs.write_json(edit_file, pending)
        for record in ({"file": None, "cny": 2}, {}):
            with self.subTest(record=record):
                staged.state["segs"] = {"0": record}
                staged.save()
                if not record:
                    (staged.dir / "clips").mkdir()
                    (staged.dir / "clips/seg1.mp4").write_bytes(b"staged")
                self.assertTrue(segments.segment_mutation_locked(self.out, 1, {}, pending, record))
                self.assertFalse(segments.reconcile_pending_segment(self.out))
                self.assertTrue(edit_file.exists())
                self.assertEqual(jobs._scan_unsettled_tasks(self.out, "film")[0][0]["kind"], "segment_edit")

    def test_c18_pending_cost_includes_prior_charge_and_flags_corruption(self):
        for prior, expected in ((1, (True, 3, 0, 0)), ("invalid", (False, 2, 0, 0))):
            with self.subTest(prior=prior):
                self.frame_pending(cny=2, prior_cny=prior)
                self.assertEqual(jobs._pending_edit_billing(self.out, {}), expected)

    def test_c19_failure_missing_billing_id_does_not_write(self):
        pending = self.frame_pending(cny=2, task_failed=True, revision=None)
        original = self.frame_edit.read_bytes()
        with self.assertRaises(InputError):
            storyboard.save_frame_failure(self.request, pending, "failed", None)
        self.assertEqual(self.frame_edit.read_bytes(), original)
        self.assertFalse(self.job.file.exists())

    def test_c19_invalid_frame_identity_fails_before_handling_terminal_edit(self):
        self.frame_pending(key="unknown", task_failed=True)
        try:
            storyboard.regenerate(self.request)
        except InputError:
            pass
        except RuntimeError:
            self.fail("terminal error processing ran before the frame identity was validated")
        else:
            self.fail("invalid frame identity was accepted")
        self.assertFalse(self.job.file.exists())

    def test_c20_resume_does_not_overwrite_live_paid_task_with_stale_edit(self):
        runner = self.runner()
        self.job.put("frames", "s1-1", task="active")
        self.job.put("frames", "s1-2", task="other-paid-task")
        self.frame_pending(submission_unlocked=True)
        snapshot = {"can_resume_frames": True, "storyboard": [], "segments": [], "review": {}}
        with mock.patch.object(runner, "snapshot", return_value=snapshot), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"):
            runner.resume("job", {})
        self.assertFalse(self.frame_edit.exists())
        self.assertEqual(film.Job(self.out).state["frames"]["s1-2"]["task"], "other-paid-task")

    def test_c20_edit_frame_does_not_overwrite_sibling_paid_task_with_stale_edit(self):
        runner = self.runner()
        runner.records["job"]["status"] = "succeeded"
        self.job.put("frames", "s1-2", task="other-paid-task")
        self.frame_pending(submission_unlocked=True)
        path = self.out / "frames/s1-1.png"
        path.write_bytes(b"frame")
        description = {"key": "s1-1", "path": path, "segment": 1, "references": []}
        with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
             mock.patch.object(runner, "snapshot", return_value={}), \
             mock.patch.object(jobs, "preflight"), mock.patch.object(runner, "launch"):
            runner.edit_frame("job", "s1-1", "New prompt", {})
        self.assertEqual(film.Job(self.out).state["frames"]["s1-2"]["task"], "other-paid-task")

    def test_c04_legacy_unknown_task_intermediate_unknown_poll_preserves_metrics(self):
        old = {"file": "clip.mp4", "cny": None, "coins": 2, "billing_complete": False, "billed_task": "paid"}
        mid = film._settled_billing(old, {"cny": None, "coins": 2, "run_s": 5, "billing_complete": False},
                                    "paid", resumed=True, segment=True)
        late = film._settled_billing(mid, {"cny": 3, "coins": 2, "run_s": 5},
                                     "paid", resumed=True, segment=True)
        self.assertEqual((late["cny"], late["coins"], late["run_s"], late["billed_task"]), (3, 2, 5, "paid"))
        self.assertIsNone(late.get("unconfirmed_billing"))
        stashed = film._stash_billing({**mid, "file": "clip.mp4"}, segment=True)
        self.assertIsNone(stashed.get("unconfirmed_billing"))

    def test_c03_single_clip_poll_phase_legacy_file_not_bound_before_download(self):
        path = self.out / "clip.mp4"
        path.write_bytes(b"stale clip")
        jobs.write_json(self.job.file, {"h3": "prompt", "task": "paid", "phase": "poll", "file": str(path)})
        with mock.patch.object(rh, "poll", return_value={"state": "done", "cny": 2, "url": "fixture"}), \
             mock.patch.object(http, "download", side_effect=OSError("download failed")), \
             self.assertRaisesRegex(OSError, "download failed"):
            self.one()
        saved = json.loads(self.job.file.read_text())
        self.assertIsNone(saved.get("media_task"))
        self.assertIsNone(saved.get("file"))

    def test_c16_save_frame_failure_marks_unconfirmed_prior_complete_false(self):
        self.job.put("frames", "s1-2", task="live", billing_complete=False,
                     unconfirmed_billing={"task": "live", "prior_complete": True})
        pending = self.frame_pending(task=None, cny=None, billing_complete=False)
        storyboard.save_frame_failure(self.request, pending, "failed", None)
        saved = film.Job(self.out).state["frames"]["s1-2"]
        self.assertIs(saved["unconfirmed_billing"]["prior_complete"], False)


if __name__ == "__main__":
    unittest.main()
