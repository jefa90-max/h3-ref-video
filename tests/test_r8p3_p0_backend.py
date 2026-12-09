"""Offline regressions for the Run 8 Pass 3 P0 closure."""
from contextlib import contextmanager
import errno
import io
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

from h3ref import colab_runtime, config, control, film, frames, media, rh
from scripts import prepare_downgrade
from workbench import jobs, segments, server, storyboard
try:
    from tests import test_r8_backend as fixtures
except ImportError:
    import test_r8_backend as fixtures


REVISION = fixtures.REVISION
EXPIRED = {"state": "failed", "error": "expired"}


class RunEightPassThree(unittest.TestCase):
    setUp = fixtures.RunEightBackendTests.setUp
    pending_segment = fixtures.RunEightBackendTests.pending_segment
    stage_frames = fixtures.RunEightBackendTests.stage_frames
    regenerate_segment = fixtures.RunEightBackendTests.regenerate_segment

    def runner(self, **fields):
        runner = jobs.Jobs(self.out, self.out / "storage")
        self.addCleanup(runner.close)
        record = {"id": "job", "output_dir": str(self.out), "kind": "film",
                  "status": "paused", "operation": "frames", "demo": False, **fields}
        runner.records["job"] = record
        jobs.write_json(self.out / "inputs/request.json", self.request)
        return runner, record

    def app(self):
        app = server.create_app(self.out / "storage", self.out / "unused.env")
        self.addCleanup(app.extensions["jobs"].close)
        return app

    def test_output_dir_is_unreadable_when_link_checks_raise_permission_error(self):
        denied = PermissionError(errno.EACCES, "Permission denied", self.out)
        real_stat = os.stat

        def stat_with_denied_output(path, *args, **kwargs):
            if path == self.out and kwargs.get("follow_symlinks", True):
                raise denied
            return real_stat(path, *args, **kwargs)

        for check in ("is_symlink", "is_junction"):
            if not hasattr(Path, check):
                continue
            with self.subTest(check=check), mock.patch.object(Path, check, side_effect=denied):
                self.assertFalse(control.is_reparse_or_symlink(self.out))
                with mock.patch.object(jobs.os, "stat", side_effect=stat_with_denied_output):
                    self.assertEqual(jobs._probe_output_dir_state(self.out), "unreadable")

    def test_p01_config_and_redaction_do_not_invert_locks(self):
        app = self.app()
        runner = app.extensions["jobs"]
        runtime = app.extensions["colab_runtime"]
        ownership = []
        with mock.patch.object(runtime, "remembered_node",
                               side_effect=lambda _: ownership.append(runner.lock._is_owned())):
            response = app.test_client().post("/api/config", json={"persist": False}, headers={"X-Workbench": "1"})
            self.assertEqual(response.status_code, 200)
        with self.subTest(path="configure"):
            self.assertEqual(ownership, [False] * len(colab_runtime.MANAGED_SLOTS))
        runner.remember_secrets({"LLM_API_KEY": "fixture-key"})
        with self.subTest(path="redact"), mock.patch.object(runner, "lock") as job_lock:
            self.assertEqual(runner.redact("fixture-key"), "[REDACTED]")
            job_lock.__enter__.assert_not_called()

    def test_p02_unreadable_post_replace_state_preserves_paid_frame(self):
        failed_sync = False

        def sync(path):
            nonlocal failed_sync
            if path == self.out and not failed_sync and self.job.state["frames"].get("s1-1", {}).get("task"):
                failed_sync = True
                raise OSError("post-replace sync failed")

        read_state = control.safe_read_state_json
        with mock.patch.object(frames, "submit", return_value="paid"), \
             mock.patch.object(control, "fsync_directory", side_effect=sync), \
             mock.patch.object(control, "safe_read_state_json",
                               side_effect=lambda *a, **kw: (None, True) if failed_sync else read_state(*a, **kw)):
            self.assertEqual(self.stage_frames(), ["s1-1"])
        self.assertTrue(failed_sync)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"].get("task"), "paid")

    def test_p03_segment_poll_does_not_adopt_or_delete_unbound_media(self):
        clip = self.out / "clips/seg1.mp4"
        tail = self.out / "clips/seg1-last.jpg"
        for phase, results in (("poll", [EXPIRED]), ("download", [{"state": "running"}, {**EXPIRED, "moderation_failed": True}])):
            with self.subTest(phase=phase):
                clip.write_bytes(b"old")
                tail.write_bytes(b"tail")
                self.job.state["segs"]["0"] = {"task": "paid", "media_task": "paid", "phase": phase}
                self.job.save()
                with mock.patch.object(rh, "poll", side_effect=results), mock.patch.object(film.time, "sleep"), \
                     mock.patch.object(media, "duration", return_value=8), mock.patch.object(media, "last_frame") as extract:
                    with self.assertRaisesRegex(RuntimeError, "expired"):
                        film._generate_segment(self.job, self.script, {"idx": 0}, [], retry_download=True)
                    extract.assert_not_called()
                self.assertTrue(clip.exists() and tail.exists())

    def test_p04_single_clip_terminal_poll_preserves_unbound_file(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"old")
        jobs.write_json(self.job.file, {"task": "paid", "phase": "poll", "media_task": "paid"})
        with mock.patch.object(rh, "poll", return_value={**EXPIRED, "moderation_failed": True}), self.assertRaises(RuntimeError):
            fixtures.CLI._cmd_one_locked(self.args, self.out)
        self.assertTrue(clip.exists())

    def test_p05_indeterminate_probe_retains_paid_video_and_task(self):
        clip = self.out / "clip.mp4"
        for reason in ("Input/output error", "Permission denied", "Resource temporarily unavailable"):
            with self.subTest(reason=reason):
                clip.write_bytes(b"local")
                jobs.write_json(self.job.file, {"task": "paid", "phase": "download", "media_task": "paid"})
                probe = subprocess.CompletedProcess(["ffprobe"], 1, stdout="", stderr=reason)
                with mock.patch.object(rh, "poll", return_value=EXPIRED), \
                     mock.patch.object(media.subprocess, "run", return_value=probe):
                    with self.assertRaises((RuntimeError, subprocess.CalledProcessError, OSError)):
                        fixtures.CLI._cmd_one_locked(self.args, self.out)
                self.assertTrue(clip.exists())
                saved = json.loads(self.job.file.read_bytes())
                self.assertEqual(saved["task"], "paid")
                self.assertFalse(saved.get("terminal_failed"))

    def test_p06_cli_auth_checks_whole_urls_across_reader_chunks(self):
        safe = "https://accounts.google.com/oauth?client_id=fixture"
        second = safe + "-second"
        manager = colab_runtime.ColabRuntimeManager(self.out)
        payload = "x" * 8180 + " " + safe + " " + second + "\n"
        child = mock.Mock(stdout=io.StringIO(payload), stdin=io.StringIO())
        child.poll.return_value = 1
        child.wait.return_value = 1
        with mock.patch.object(colab_runtime, "find_colab_bin", return_value="colab"), \
             mock.patch.object(config, "video_settings", return_value={"colab_auth": "keyring"}), \
             mock.patch.object(colab_runtime.subprocess, "Popen", return_value=child), \
             mock.patch.object(manager, "_safe_drive_auth_url", return_value=None) as review, \
             self.assertRaises(RuntimeError):
            manager.start_cli_auth({})
        self.assertEqual([call.args[0] for call in review.call_args_list], [safe, second])

    def test_p07_auth_validation_inspects_nested_query_encodings(self):
        manager = colab_runtime.ColabRuntimeManager(self.out)
        prefix = "https://accounts.google.com/oauth?state="
        for encoded in ("Bearer+fixturetoken", "1%252F%252Ffixturetoken"):
            with self.subTest(encoded=encoded):
                self.assertIsNone(manager._safe_drive_auth_url(prefix + encoded))
        safe = prefix + "fixture&redirect_uri=https%3A%2F%2Fexample.invalid"
        self.assertEqual(manager._safe_drive_auth_url(safe), safe)

    def test_p08_downgrade_blocks_dirty_segment_with_disk_media(self):
        clip = self.out / "clips/seg1.mp4"
        clip.write_bytes(b"paid")
        (self.out / "clips/seg1-last.jpg").write_bytes(b"tail")
        self.job.put("segs", "0", file=str(clip), cny=1)
        jobs.write_json(self.out / "inputs/review.json", {"dirty_segments": [1]})
        with self.assertRaisesRegex(ValueError, r"segs\.0"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})

    def test_p09_downgrade_blocks_tasks_hidden_by_legacy_subtitles(self):
        with self.subTest(location="live"):
            self.job.put("segs", "0", task="paid", phase="poll", subtitles={})
            with self.assertRaisesRegex(ValueError, "segs"):
                prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})
        self.job.state["segs"].clear()
        self.job.save()
        self.pending_segment(with_clip=False, task="paid", phase="poll", subtitles={})
        with self.subTest(location="staged"), self.assertRaisesRegex(ValueError, "segs"):
            prepare_downgrade._inspect_film(self.out, {"status": "succeeded"})

    def assert_pending_state_unreadable(self, staged_state, **edit_fields):
        self.job.save()
        jobs.write_json(self.segment_edit, {"number": 1, "revision": REVISION, **edit_fields})
        if staged_state is not None:
            staged_dir = self.out / "inputs" / f"segment-{REVISION}"
            staged_dir.mkdir(exist_ok=True)
            jobs.write_json(staged_dir / "state.json", staged_state)
        self.assertEqual((jobs._pending_edit_billing(self.out, self.job.state)[0],
                          jobs._scan_unsettled_tasks(self.out, "film")[1]), (False, True))

    def test_p10_missing_target_after_paid_or_indeterminate_attempt(self):
        for attempt in ({"task_present": True}, {"side_effects": "unknown"}, "invalid"):
            with self.subTest(attempt=attempt):
                self.assert_pending_state_unreadable({"segs": {}}, attempt_error=attempt)

    def test_p11_started_or_corrupt_staging_is_unreadable(self):
        for staged_state, phase in ((None, "rewrite"), ({"segs": {}}, "generation"), ({}, None)):
            with self.subTest(phase=phase):
                self.assert_pending_state_unreadable(staged_state, phase=phase)

    def test_p12_malformed_frame_identity_blocks_mutation_and_retrieval(self):
        malformed = {"key": ["s1-1"], "revision": REVISION, "task": "paid"}
        with self.subTest(path="blocker"):
            self.assertIsNotNone(jobs._frame_edit_blocker(self.request, malformed, [],
                                                         {"state": self.job.state}, 1))
        with self.subTest(path="retrieve"):
            self.assertFalse(jobs._retrievable_frame_edit(malformed))

    def test_p13_terminal_reconciliation_matches_normalized_previous_billing(self):
        previous = {"task": "old", "billed_task": "old", "prior_cny": 1}
        pending = {"number": 1, "revision": REVISION, "previous": previous}
        staged = {"task": "replacement", "terminal_failed": True}
        active = dict(previous)
        segments._reconcile_failed_clipless_segment(active, pending, staged)
        self.assertFalse(segments.pending_superseded(active, pending, staged, out=self.out, number=1))

    def test_p14_unchanged_nan_snapshot_is_equal_but_billing_remains_invalid(self):
        active = {"coins": float("nan")}
        pending = {"revision": REVISION, "previous": {"coins": float("nan")}}
        self.assertFalse(segments.pending_superseded(active, pending, {}, out=self.out, number=1))
        for other in (None, 0.0, False):
            self.assertFalse(frames._strict_value_equal(active["coins"], other))
        self.assertIsNone(frames.finite_nonnegative_number(active["coins"]))

    def test_p15_publishing_cannot_overwrite_new_live_submission(self):
        staged = {"task": "staged", "terminal_failed": True}
        pending = {"number": 1, "publishing": True, "revision": REVISION, "previous": {"revision": "original"}}
        for live_fields in ({"submission_unknown": True}, {"task": "live"}):
            with self.subTest(live_fields=live_fields):
                active = {"revision": "original", **live_fields}
                self.assertTrue(segments.pending_superseded(active, pending, staged, out=self.out, number=1))

    def test_p16_publication_preserves_incomplete_prior_billing(self):
        for prior_fields in ({"prior": "bad"}, {}):
            with self.subTest(prior_fields=prior_fields):
                (self.out / "clips/seg1.mp4").unlink(missing_ok=True)
                (self.out / "clips/seg1-last.jpg").unlink(missing_ok=True)
                self.job.state["segs"] = {}
                self.job.save()
                self.pending_segment(file="clips/seg1.mp4", task="paid", coins=2,
                                     prior_billing_complete=False,
                                     unconfirmed_billing={"task": "paid", "prior_complete": True, **prior_fields})
                with mock.patch.object(segments, "staged_download_available", return_value=True), \
                     mock.patch.object(film, "segment_download_complete", return_value=True):
                    self.regenerate_segment()
                saved = film.Job(self.out).state["segs"]["0"]["unconfirmed_billing"]
                self.assertIs(saved["prior_complete"], False)

    def test_p17_retry_snapshots_transferred_terminal_billing(self):
        self.job.put("segs", "0", cny=1, attempt_blocked=True)
        self.pending_segment(with_clip=False, task="paid", cny=2, terminal_failed=True)
        preparation = {"revision": "b" * 32, "number": 1, "previous": dict(self.job.state["segs"]["0"])}
        with mock.patch.object(segments, "regeneration_plan", return_value=preparation), \
             mock.patch.object(segments, "record_assembly"):
            segments.prepare_regeneration(self.request, 1, None)
        live = film.Job(self.out).state["segs"]["0"]
        pending = json.loads(self.segment_edit.read_bytes())
        self.assertFalse(segments.pending_superseded(live, pending, {}, out=self.out, number=1))
        self.assertNotIn("attempt_blocked", live)

    def test_p18_json_requires_unicode_scalar_strings(self):
        provider = self.app().json
        for malformed in ({chr(0xD800): "fixture"}, {"fixture": [chr(0xDFFF)]}):
            with self.subTest(malformed=repr(malformed)), self.assertRaises(ValueError):
                provider.loads(json.dumps(malformed))
        self.assertEqual(provider.loads(json.dumps({"text": "🙂"})), {"text": "🙂"})

    # Generated by /ship coverage audit
    # Value: protects=HTTP endpoints using _optional_json_object and WorkbenchJSONProvider reject lone UTF-16 surrogates with HTTP 400; fails_when=_check_json_strings is omitted from _optional_json_object or HTTP error handling returns 500; why_new=test_p18 only calls app.json.loads directly and never exercises _optional_json_object or Flask routes; seam=none; no_claim=WSGI proxy/reverse-proxy raw byte framing (Flask test_client; unit only)
    def test_http_endpoints_reject_lone_utf16_surrogates(self):
        app = self.app()
        client = app.test_client()
        headers = {"X-Workbench": "1"}
        for path, raw in (
            ("/api/jobs/job/pause", '{"operation_id": "\\ud800"}'),
            ("/api/jobs/job/resume", '{"\\udfff": "x"}'),
            ("/api/jobs/job/stop", '{"operation_id": "\\udc00"}'),
        ):
            with self.subTest(path=path):
                res = client.post(path, data=raw, content_type="application/json", headers=headers)
                self.assertEqual(res.status_code, 400)
                self.assertEqual(res.mimetype, "application/problem+json")
                self.assertEqual(res.get_json()["code"], "request_json_invalid")

        res_create = client.post(
            "/api/jobs",
            data='{"kind": "one", "demo": true, "prompt": "\\ud800"}',
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(res_create.status_code, 400)

    def test_p19_frame_edit_keeps_worker_lock_until_companions_are_restored(self):
        self.request["operation"] = "frame"
        runner, _ = self.runner(operation="frame", status="succeeded")
        self.job.put("frames", "s1-1", error="failed")
        description = {"key": "s1-1", "path": self.out / "frames/s1-1.png", "segment": 1, "references": []}
        lock = mock.Mock()
        order = mock.Mock()
        order.attach_mock(lock, "lock")

        @contextmanager
        def rollback(*args, **kwargs):
            try:
                yield
            finally:
                order.restore()

        with mock.patch.object(storyboard, "plan", return_value=(self.script, [], {}, [description])), \
             mock.patch.object(jobs, "_load_validated_request", return_value=(self.request, False)), \
             mock.patch.object(runner, "snapshot", return_value={}), mock.patch.object(jobs, "preflight"), \
             mock.patch.object(runner, "_rollback_companion_files", side_effect=rollback), \
             mock.patch.object(runner, "restart", side_effect=OSError("restart failed")), \
             mock.patch.object(runner, "_acquire_job_posix_lock", return_value=(lock, self.out)), \
             self.assertRaisesRegex(OSError, "restart failed"):
            runner.edit_frame("job", "s1-1", "New prompt", {})
        self.assertEqual(order.mock_calls, [mock.call.restore(), mock.call.lock.close()])

    def test_p20_launch_failure_holds_lock_during_rollback_and_summary(self):
        runner, record = self.runner(state_seeded=True)
        order = mock.Mock()
        runner._pending_worker_locks["job"] = order.lock
        with mock.patch.object(control, "unlink_control_file", side_effect=OSError("launch failed")), \
             mock.patch.object(runner, "_restore_drain_operation_if_needed", side_effect=order.restore), \
             mock.patch.object(runner, "_persist_settled_summary_fields", side_effect=order.summary), \
             mock.patch.object(runner, "save", side_effect=OSError("save failed")), \
             self.assertRaisesRegex(OSError, "launch failed"):
            runner.launch(record, self.request, {})
        self.assertEqual([call[0] for call in order.mock_calls], ["restore", "summary", "lock.close"])
        self.assertTrue(order.summary.call_args.kwargs["require_state_file"])
        self.assertEqual(runner._record_generation["job"], 1)

    def test_p21_restart_marks_state_seeded_after_durable_creation(self):
        runner, record = self.runner()
        saves = []

        def save(candidate):
            saves.append((candidate.get("state_seeded"), self.job.file.exists()))

        with mock.patch.object(runner, "save", side_effect=save), \
             mock.patch.object(runner, "launch"), mock.patch.object(runner, "snapshot"):
            runner.restart(record, self.request, {})
        self.assertEqual(saves, [(False, False), (True, True)])

    def test_p22_orphan_exit_waits_for_worker_lock_release(self):
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix", "kill": mock.Mock(), "killpg": mock.Mock(),
                                     "getpid": lambda: 10, "getpgrp": lambda: 10})
        order = mock.Mock()
        order.process_alive.return_value = False
        order.group_alive.return_value = False
        order.probe.side_effect = ["held", "unlocked"]
        fake_signal = SimpleNamespace(SIGTERM=15, SIGKILL=9)
        with mock.patch.object(jobs, "os", fake_os), mock.patch.object(jobs, "signal", fake_signal), \
             mock.patch.object(jobs, "_pid_reused", return_value=False), \
             mock.patch.object(jobs, "process_alive", side_effect=order.process_alive), \
             mock.patch.object(jobs, "_posix_group_alive", side_effect=order.group_alive), \
             mock.patch.object(jobs, "probe_worker_lock", side_effect=order.probe), mock.patch.object(jobs.time, "sleep"):
            jobs._terminate_verified_orphan(345, "fixture", self.out)
        self.assertEqual([call[0] for call in order.mock_calls], ["process_alive", "group_alive", "probe", "probe"])
        fake_os.kill.assert_not_called()
        fake_os.killpg.assert_not_called()
