"""Offline regressions for Run 8 Pass 1."""
import ctypes
import errno
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import colab_runtime, config, control, film, frames, http, media, rh
from scripts import ab_eval, ab_state, prepare_downgrade
from workbench import jobs, processes, segments, server, storyboard
from workbench.i18n import InputError


REVISION = "a" * 32
KEY = "s1-1"
HEADERS = {"X-Workbench": "1", "Origin": "http://localhost"}


class RunEightPassOne(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.out = self.root / "out"
        for name in ("inputs", "frames", "clips", "prompts"):
            (self.out / name).mkdir(parents=True, exist_ok=True)
        self.job = film.Job(self.out)
        self.job.save()
        self.frame = self.out / "frames/s1-1.png"
        self.frame_edit = self.out / "inputs/frame-edit.json"
        self.clip = self.out / "clips/seg1.mp4"
        self.tail = self.out / "clips/seg1-last.jpg"
        self.segment_edit = self.out / "inputs/segment-edit.json"
        script = {"aspect": "9:16", "shots": [{"start": 0, "end": 8, "action": "Walk."}]}
        self.request = {"output_dir": str(self.out), "kind": "film", "operation": "frame",
                        "film": script, "frames": "shot", "demo": False, "lang": "en"}
        jobs.write_json(self.out / "inputs/film.json", script)
        jobs.write_json(self.out / "inputs/request.json", self.request)

    def register(self, runner, **fields):
        record = {"id": "job", "output_dir": str(self.out), "kind": "film", "operation": "frame",
                  "status": "paused", "demo": False, "lang": "en", **fields}
        runner.records["job"] = record
        runner.save(record)
        return record

    def runner(self):
        runner = jobs.Jobs(self.root, self.root / "storage")
        self.addCleanup(runner.close)
        return runner

    def app(self):
        app = server.create_app(storage=self.root / "storage", env_path=self.root / ".env")
        runner = app.extensions["jobs"]
        self.addCleanup(runner.close)
        self.register(runner)
        return app

    def draft_frame(self, **fields):
        draft = {"key": KEY, "revision": REVISION, "prompt": "edit", "previous": {}, **fields}
        jobs.write_json(self.frame_edit, draft)
        return draft

    def live_frame(self):
        return film.Job(self.out).state["frames"][KEY]

    def draft_segment(self, staged_record, *, stage_files=True, **fields):
        draft = {"revision": REVISION, "number": 1, "previous": {}, **fields}
        jobs.write_json(self.segment_edit, draft)
        staged = film.Job(self.out / "inputs" / f"segment-{REVISION}")
        (staged.dir / "clips").mkdir()
        staged.put("segs", "0", **staged_record)
        if stage_files:
            for name in (self.clip.name, self.tail.name):
                (staged.dir / "clips" / name).write_bytes(b"staged")
        return draft, staged

    def regenerate_segment(self):
        request = {**self.request, "operation": "segment", "segment": 1, "segment_revision": REVISION}
        with mock.patch.object(media, "duration", return_value=8):
            segments.regenerate(request)

    def test_e01_running_repoll_cannot_replace_valid_image_with_corruption(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        previous = self.frame.read_bytes()
        for published in (True, False):
            statuses = [{"state": "running"}, {"state": "done", "url": "fixture"}]
            with self.subTest(published=published), mock.patch.object(frames, "poll", side_effect=statuses), \
                 mock.patch.object(frames.time, "sleep"), \
                 mock.patch.object(http, "download", side_effect=lambda url, path: path.write_bytes(b"bad")):
                with self.assertRaisesRegex(RuntimeError, "Invalid replacement frame"):
                    frames.draw("prompt", [], "9:16", self.frame, task="paid", published=published)
                self.assertEqual(self.frame.read_bytes(), previous)
                self.assertEqual(list(self.frame.parent.iterdir()), [self.frame])

    def test_e02_state_save_checks_utf8_read_budget_before_replace(self):
        before = self.job.file.read_bytes()
        self.job.state["frames"][KEY] = {"prompt": "景" * 50}
        with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 145):
            with self.assertRaisesRegex(OSError, "State file exceeds 145 bytes"):
                self.job.save()
        self.assertEqual(self.job.file.read_bytes(), before)

    def test_e03_non_json_404_rescues_valid_previously_downloaded_frame(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        with mock.patch.object(config, "apimart_key", return_value="fixture"), \
             mock.patch.object(http, "request", side_effect=http.HTTPResponseError(404, "not found")):
            self.assertIsNone(frames.draw("prompt", [], "9:16", self.frame, task="paid",
                                          published=True, verified_publication=False))

    def test_e04_late_runninghub_seconds_survive_partial_billing(self):
        item = {"fileUrl": "https://example.invalid/clip.mp4", "fileType": "mp4"}
        with mock.patch.object(rh, "_post", side_effect=[
            {"code": 0, "data": [item]},
            {"code": 0, "data": [{**item, "taskCostTime": 97, "consumeMoney": 0.3, "consumeCoins": 100}]},
        ]):
            record = {}
            for _ in range(2):
                status = rh.poll("paid", report_billing=True)
                record = film._settled_billing(record, {
                    "cny": status["cny"], "coins": status["coins"], "run_s": status["run_seconds"],
                    "billing_complete": status["billing_complete"],
                }, "paid", resumed=True, segment=True)
        self.assertEqual((record["run_s"], record["coins"], record["billing_complete"]), (97, 100, True))

    def test_e05_stashing_task_billing_retains_unconfirmed_edit_revision(self):
        record = {"cny": 3, "billed_edit_revision": REVISION,
                  "unconfirmed_billing": {"task": "old", "prior_complete": True, "edit_revision": REVISION}}
        self.assertEqual(film._stash_billing(record)["unconfirmed_billing"], {"edit_revision": REVISION})

    def test_e06_ab_eval_records_failed_image_charge(self):
        journal = ab_state.Journal(self.out / "ab_state.json", "fixture", "fingerprint", ab_state.money(5), resume=False)
        run = ab_eval.Run(self.out, {}, None, None, {"image": 1}, None, dry_run=False, journal=journal)
        with mock.patch.object(frames, "submit", return_value="paid"), mock.patch.object(
            frames, "poll", return_value={"state": "failed", "error": "provider error", "cny": 0.8},
        ):
            self.assertIsNone(run.image("frame", "prompt", [], "9:16"))
        self.assertEqual(journal.committed_cny(), ab_state.money("0.8"))
        self.assertEqual(journal.steps["frame"]["status"], "failed")

    def test_e07_environmental_ffmpeg_error_does_not_mark_paid_media_corrupt(self):
        for detail in ("Cannot allocate memory", "Too many open files", "Unrecognized option 'update'",
                       "dyld: Library not loaded", "Nicht genügend Speicher", "worker configuration"):
            with self.subTest(detail=detail):
                self.assertFalse(film.is_corrupt_media_tail_error(
                    subprocess.CalledProcessError(1, "ffmpeg", stderr=detail.encode())))
        self.assertFalse(film.is_corrupt_media_tail_error(RuntimeError("unexpected ffmpeg failure")))
        self.assertTrue(film.is_corrupt_media_tail_error(RuntimeError("last_frame failed to extract a frame from clip.mp4")))
        self.assertTrue(film.is_corrupt_media_tail_error(
            subprocess.CalledProcessError(1, "ffmpeg", stderr=b"moov atom not found")))

    def test_e08_drive_auth_suppresses_secrets_and_enforces_exact_cap(self):
        prefix = "https://accounts.google.com/"
        limit = colab_runtime._MAX_DRIVE_AUTH_URL_CHARS
        secret = "fixture-provider-secret"
        for url, expected in (
            (prefix + "a" * (limit - len(prefix)), True),
            (prefix + "a" * (limit - len(prefix) + 1), False),
            (prefix + "o/oauth2/auth?state=" + secret, False),
            (prefix + "o/oauth2/auth?state=ya29.fixture", False),
            (prefix + "o/oauth2/auth?access_token=fixture", False),
        ):
            with self.subTest(length=len(url), expected=expected):
                manager = colab_runtime.ColabRuntimeManager(self.out, drive_auth_timeout=0.5,
                                                           redactor=lambda text: text.replace(secret, "[REDACTED]"))
                slot = manager._slot("primary")
                observed = []
                child = mock.Mock(stdout=io.StringIO("x" * 70000 + " " + url
                                                     + "\nPress Enter after you have granted access\n"))

                def poll():
                    with manager._lock:
                        if slot.active_state == "awaiting_drive_auth":
                            if not observed:
                                observed.append(slot.auth_url)
                            return 0
                    return 0 if child.stdout.closed else None

                child.poll.side_effect = poll
                child.wait.return_value = 0
                with mock.patch.object(colab_runtime.subprocess, "Popen", return_value=child):
                    manager._run_drivemount_once("colab", "keyring", "fixture", {})
                self.assertEqual(observed, [url if expected else None])

    def test_e08_status_rescrubs_drive_url_against_newly_registered_secrets(self):
        manager = colab_runtime.ColabRuntimeManager(self.out, redactor=lambda text: text.replace("late-secret", "[REDACTED]"))
        slot = manager._slot("primary")
        slot.active_state = "awaiting_drive_auth"
        slot.auth_url = "https://accounts.google.com/o/oauth2/auth?state=late-secret"
        with mock.patch.object(colab_runtime, "probe_comfyui", return_value={}), \
             mock.patch.object(colab_runtime.shutil, "which", return_value=None):
            status = manager.status({})
        self.assertNotIn("late-secret", json.dumps(status))

    def test_e09_legacy_billed_task_partial_poll_upgrades_without_double_counting(self):
        record = {"task": "paid", "billed_task": "paid", "cny": None, "coins": 50, "run_s": 10,
                  "billing_complete": False, "file": None}
        partial = film._settled_billing(record, {"cny": 0.5, "coins": 50, "run_s": 10, "billing_complete": False},
                                        "paid", resumed=True, segment=True)
        self.assertIn("unconfirmed_billing", partial)
        settled = film._settled_billing(partial, {"cny": 0.8, "coins": 50, "run_s": 10},
                                        "paid", resumed=True, segment=True)
        self.assertEqual((settled["cny"], settled["coins"], settled["run_s"], settled["billing_complete"]),
                         (0.8, 50, 10, True))

    def test_e10_missing_repoll_cost_preserves_durably_settled_batch_frame(self):
        self.job.put("frames", KEY, task="paid", billed_task="paid", cny=0.17, billing_complete=True)
        Image.new("RGB", (2, 2)).save(self.frame)
        script = self.request["film"]
        planned = film.plan(script["shots"])
        with mock.patch.object(frames, "poll", return_value={"state": "failed", "expired": True, "cny": None}):
            self.assertEqual(film.stage_frames(self.job, script, planned, {0: film.refs(script, planned[0], "shot")},
                                              resume_tasks=True, optimize_storyboard=False), [])
        self.assertTrue(self.live_frame()["billing_complete"])

    def test_e11_failed_edit_bills_task_on_previously_settled_frame(self):
        self.job.put("frames", KEY, file=str(self.frame), task="old", billed_task="old", cny=1)
        Image.new("RGB", (2, 2)).save(self.frame)
        draft = self.draft_frame(task="new", cny=0.5)
        storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertEqual((self.live_frame()["billed_task"], self.live_frame()["cny"]), ("new", 1.5))

    def test_k2_accounted_failed_edit_revision_allows_cli_and_downgrade(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        self.job.put("frames", KEY, file=str(self.frame), cny=1.5, billed_edit_revision=REVISION,
                     task_failed=True, error="failed")
        self.draft_frame(cny=0.5, task_failed=True, previous={"cny": 1})
        with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}):
            self.assertIsNone(film._workbench_activity_locked(self.out))
        prepare_downgrade._inspect_film(self.out, {"demo": False, "kind": "film", "operation": "frame",
                                                 "output_dir": str(self.out)})

    def test_e12_unpriced_task_cannot_transfer_prior_cost_without_revision(self):
        draft = self.draft_frame(task="unpriced", prior_cny=0.5, cny=None, revision=None, task_failed=True)
        self.assertFalse(jobs._frame_edit_safe_to_route_away(draft, False, out_dir=self.out))
        with self.assertRaises(InputError):
            jobs._require_discardable_frame_edit(self.out, draft, "frame_operation")
        with self.assertRaises(InputError):
            storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertEqual(film.Job(self.out).state["frames"], {})

    def test_k3_failed_edit_validation_precedes_companion_file_write(self):
        self.job.put("frames", KEY, task="live")
        draft = self.draft_frame(task="stale", cny=0.5, revision="../bad", submission_unknown=True)
        before = self.frame_edit.read_bytes()
        with self.assertRaises(InputError):
            storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertEqual(self.frame_edit.read_bytes(), before)

    def test_e13_failed_edit_billing_deduplicates_after_cli_replaces_task(self):
        draft = self.draft_frame(task="paid", cny=1)
        storyboard.save_frame_failure(self.request, draft, "failed", None)
        job = film.Job(self.out)
        job.put("frames", KEY, billed_task="cli", task="cli", cny=3, file=str(self.frame))
        self.assertEqual(jobs._pending_edit_billing(self.out, job.state)[1], 0)
        storyboard.save_frame_failure(self.request, draft, "failed", None)
        self.assertEqual(self.live_frame()["cny"], 3)

    def test_e14_uncosted_live_task_image_does_not_poison_prior_edit_billing(self):
        self.job.put("frames", KEY, task="live", cny=None, file=None,
                     unconfirmed_billing={"task": "live", "prior_complete": True})
        Image.new("RGB", (2, 2)).save(self.frame)
        storyboard.save_frame_failure(self.request, self.draft_frame(task="failed", cny=0.5), "failed", None)
        settled = film._settled_billing(self.live_frame(), {"cny": 1}, "live", resumed=True)
        self.assertEqual((settled["cny"], settled["billing_complete"]), (1.5, True))
        self.job.put("frames", KEY, task="live2", cny=None, file=None, prior_cny=1.0, prior_billing_complete=False,
                     unconfirmed_billing={"task": "live2", "prior_complete": True})
        storyboard.save_frame_failure(self.request, self.draft_frame(task="failed2", cny=0.5, revision="b" * 32), "failed", None)
        self.assertFalse(self.live_frame()["unconfirmed_billing"]["prior_complete"])

    def test_e15_regenerate_rejects_live_cli_task_and_superseded_snapshot(self):
        self.draft_frame()
        for live in ({"task": "cli"}, {"submission_unknown": True},
                     {"task": "cli", "file": str(self.frame), "cny": 0.5}):
            with self.subTest(live=live):
                self.job.state["frames"][KEY] = live
                self.job.save()
                with mock.patch.object(frames, "draw", side_effect=AssertionError("duplicate submission")) as draw:
                    with self.assertRaises(InputError):
                        storyboard.regenerate(self.request)
                    draw.assert_not_called()

    def test_e15_active_frame_draft_does_not_bypass_live_segment_lock(self):
        runner = self.runner()
        self.register(runner, has_unsettled_tasks=False, state_unreadable=False)
        self.draft_frame()
        self.job.put("segs", "0", task="accepted-by-cli")
        snapshot = runner.snapshot("job", include_logs=False)
        self.assertFalse(snapshot["state_unreadable"])
        self.assertFalse(snapshot["can_resume_video"])

    def test_e16_publishing_frame_keeps_unpriced_legacy_backed_up_frame_incomplete(self):
        Image.new("RGB", (2, 2)).save(self.frame)
        previous = {"file": None, "cny": None, "prior_cny": 1}
        self.job.put("frames", KEY, **previous)
        self.draft_frame(downloaded=True, cny=2, previous=previous)
        Image.new("RGB", (3, 3)).save(self.out / "inputs" / f"frame-{REVISION}.png")
        storyboard.regenerate(self.request)
        self.assertEqual((self.live_frame()["cny"], self.live_frame()["billing_complete"]), (3, False))

    def test_e17_failed_segment_transfer_fails_closed_on_unpriced_or_corrupt_live_data(self):
        for fields in ({"file": "clips/seg1.mp4", "cny": None}, {"downloaded": True, "cny": None},
                       {"cny": -5}, {"cny": True}, {"cny": float("inf")}, {"cny": float("nan")},
                       {"prior_coins": -5}, {"prior_run_s": True}):
            with self.subTest(fields=fields):
                live = {"prior_cny": 1, **fields}
                self.assertTrue(segments._transfer_failed_staged_billing(live, {"revision": REVISION, "number": 1},
                                                                         {"cny": 2}))
                self.assertFalse(live["billing_complete"])
        live = {"cny": 3, "prior_cny": 1}
        segments._transfer_failed_staged_billing(live, {"revision": REVISION, "number": 1}, {"cny": 2})
        self.assertEqual((live["cny"], live["prior_cny"]), (5, 5))

    def test_e18_matching_unconfirmed_tail_can_recover_but_corrupt_prior_cannot(self):
        for prior, expected in ((None, True), ({"cny": -1}, False), ({"run_s": -1}, False)):
            with self.subTest(prior=prior):
                pending = {"task": "live", "prior_complete": True}
                live = {"task": "live", "file": "clips/seg1.mp4", "phase": "tail", "cny": None,
                        "billing_complete": False, "unconfirmed_billing": pending}
                if prior is not None:
                    pending.update(prior=prior, partial={"cny": 1})
                    live.update(cny=1, billed_task="live")
                segments._transfer_failed_staged_billing(live, {"revision": REVISION, "number": 1}, {"cny": 2})
                self.assertIs(live["unconfirmed_billing"]["prior_complete"], expected)

    def test_e19_clipless_unpriced_failed_segment_never_stamps_billed_task(self):
        live = {"cny": 1}
        segments._reconcile_failed_clipless_segment(live, {"revision": REVISION, "number": 1},
                                                    {"task": "failed", "terminal_failed": True, "cny": None})
        self.assertIsNone(live["billed_task"])

    def test_e20_committed_publication_finalizes_without_repolling(self):
        self.clip.write_bytes(b"published")
        self.tail.write_bytes(b"published tail")
        self.job.put("segs", "0", revision=REVISION, file=str(self.clip), cny=2)
        self.draft_segment({"task": "paid", "cny": 2}, stage_files=False, publishing=True, generated=True)
        with mock.patch.object(film, "gen_segment", side_effect=AssertionError("already committed")):
            self.regenerate_segment()
        pending = json.loads(self.segment_edit.read_text())
        self.assertTrue(pending["applied"])
        self.assertFalse(pending["publishing"])

    def test_e20_terminal_expiry_restores_backups_before_clearing_publish_marker(self):
        self.clip.write_bytes(b"partly published")
        self.tail.write_bytes(b"new tail")
        pending, staged = self.draft_segment({"task": "paid", "cny": 2, "h3": "prompt"},
                                             stage_files=False, publishing=True, generated=True, prompt="prompt")
        backup = staged.dir / "previous-seg1.mp4"
        backup.write_bytes(b"backup")
        pending["files"] = {"clips/seg1.mp4": {"previous": str(backup)}, "clips/seg1-last.jpg": {"previous": None}}
        jobs.write_json(self.segment_edit, pending)

        def expire(job, *args, **kwargs):
            job.put("segs", "0", terminal_failed=True)
            raise RuntimeError("expired")

        with mock.patch.object(segments, "prepare_prompt"), mock.patch.object(film, "gen_segment", side_effect=expire):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                self.regenerate_segment()
        self.assertEqual(self.clip.read_bytes(), b"backup")
        self.assertFalse(self.tail.exists())
        pending = json.loads(self.segment_edit.read_text())
        self.assertFalse(pending["publishing"])
        self.assertFalse(pending["generated"])
        self.assertNotIn("files", pending)

    def test_e21_clip_publication_keeps_unpriced_legacy_billing_incomplete(self):
        self.clip.write_bytes(b"unpriced")
        previous = {"cny": None, "prior_cny": 1}
        self.job.put("segs", "0", **previous)
        self.draft_segment({"file": "clips/seg1.mp4", "cny": 2}, generated=True,
                           version=segments.clip_version(self.clip, self.out), previous=previous)
        self.regenerate_segment()
        live = film.Job(self.out).state["segs"]["0"]
        self.assertEqual((live["cny"], live["billing_complete"]), (3, False))

    def test_e22_publication_marker_and_staged_artifacts_are_synced_before_swap(self):
        _, staged = self.draft_segment({"file": "clips/seg1.mp4", "cny": 2})
        events = []
        sync = control.fsync_directory
        write = segments.write_json
        publish = segments.publish_file

        def write_pending(path, payload):
            if path == self.segment_edit:
                events.append(("write", "publishing" if payload.get("publishing") else "generated"))
            write(path, payload)

        def sync_directory(path):
            events.append(("fsync", path))
            sync(path)

        def publish_artifact(source, target):
            events.append(("publish", target))
            publish(source, target)

        with mock.patch.object(segments, "write_json", side_effect=write_pending), \
             mock.patch.object(control, "fsync_directory", side_effect=sync_directory), \
             mock.patch.object(segments, "publish_file", side_effect=publish_artifact):
            self.regenerate_segment()
        generated = events.index(("write", "generated"))
        publishing = events.index(("write", "publishing"))
        swap = events.index(("publish", self.clip))
        self.assertIn(("fsync", staged.dir / "clips"), events[:generated])
        for synced in (staged.dir, self.segment_edit.parent):
            self.assertIn(("fsync", synced), events[publishing:swap])
        self.clip.unlink()
        self.tail.unlink()
        self.job.state["segs"].clear()
        self.job.save()
        jobs.write_json(self.segment_edit, {"revision": REVISION, "number": 1, "previous": {}})
        candidate_stat = (staged.dir / "clips" / self.clip.name).stat()
        real_fsync_fd = control._fsync_fd

        def fail_on_candidate_fsync(fd):
            if os.path.samestat(os.fstat(fd), candidate_stat):
                raise PermissionError(errno.EACCES, "denied")
            real_fsync_fd(fd)

        fake_nt = SimpleNamespace(**{**vars(os), "name": "nt"})
        with mock.patch.object(segments, "os", fake_nt), \
             mock.patch.object(control, "_fsync_fd", side_effect=fail_on_candidate_fsync):
            self.regenerate_segment()

    def test_e22_previously_generated_clip_must_still_be_decodable(self):
        self.draft_segment({"file": "clips/seg1.mp4", "cny": 2}, generated=True)
        request = {**self.request, "operation": "segment", "segment": 1, "segment_revision": REVISION}
        with mock.patch.object(media, "duration", return_value=0), self.assertRaisesRegex(InputError, "segment_media"):
            segments.regenerate(request)
        self.assertFalse(self.clip.exists())

    def test_e23_unlock_frame_checks_legacy_output_before_collapsing_prior_charge(self):
        runner = self.runner()
        self.register(runner, has_unsettled_tasks=False, state_unreadable=False)
        unknown = {"submission_unknown": True, "file": None, "cny": None, "prior_cny": 1, "prior_billing_complete": True}
        self.job.put("frames", KEY, **unknown)
        Image.new("RGB", (2, 2)).save(self.frame)
        token = storyboard.frame_unlock_token(KEY, state_record=unknown, pending_record={})
        runner.unlock_frame("job", KEY, token)
        self.assertFalse(self.live_frame()["billing_complete"])

    def test_e24_unlock_frame_cannot_clear_unknown_state_when_state_file_is_missing(self):
        runner = self.runner()
        self.register(runner, status="interrupted")
        self.job.file.unlink()
        draft = self.draft_frame(submission_unknown=True)
        token = storyboard.frame_unlock_token(KEY, state_record={}, pending_record=draft)
        with self.assertRaises(InputError):
            runner.unlock_frame("job", KEY, token)
        self.assertTrue(json.loads(self.frame_edit.read_text())["submission_unknown"])

    def test_e25_failed_companion_rollback_keeps_transferred_billing_and_new_revision(self):
        runner = self.runner()
        record = self.register(runner)
        jobs.write_json(self.segment_edit, {"revision": "old"})
        transferred = b'{"frames": {}, "segs": {"0": {"cny": 3.5}}}'
        staged = self.out / "inputs" / f"segment-{REVISION}"
        write = control.atomic_write_bytes_safe

        def fail_edit_restore(path, raw):
            if path == self.segment_edit:
                raise OSError("refusing to restore draft")
            write(path, raw)

        with mock.patch.object(control, "atomic_write_bytes_safe", side_effect=fail_edit_restore), \
             self.assertRaisesRegex(RuntimeError, "restart failed"):
            with runner._rollback_companion_files(self.out, record, (self.segment_edit.name,),
                                                   include_state=True, created_staged_revs=[REVISION]):
                self.job.file.write_bytes(transferred)
                self.segment_edit.write_text(json.dumps({"revision": REVISION}))
                staged.mkdir()
                raise RuntimeError("restart failed")
        self.assertEqual(self.job.file.read_bytes(), transferred)
        self.assertTrue(staged.is_dir())
        self.assertTrue(record["state_unreadable"])
        self.assertFalse(record["billing_complete"])

    def test_e26_discard_updates_latest_failed_prompt_and_preserves_rendered_prompt(self):
        for with_file in (True, False):
            with self.subTest(with_file=with_file):
                self.job.put("frames", KEY, prompt="rendered", failed_prompt="old rejected prompt",
                             error="moderated", moderation_error="policy", file=str(self.frame) if with_file else None)
                jobs._save_discarded_frame_error(self.out, {"key": KEY, "prompt": "safe edit"}, "timeout")
                live = self.live_frame()
                self.assertEqual((live["prompt"], live["failed_prompt"]),
                                 ("rendered", "safe edit") if with_file else ("safe edit", None))

    def test_e27_linux_boot_mismatch_proves_reuse_with_dead_leader(self):
        with mock.patch.object(jobs, "os", SimpleNamespace(name="posix", getpid=lambda: 2)), \
             mock.patch.object(jobs.sys, "platform", "linux"), \
             mock.patch.object(jobs, "process_alive", return_value=False), \
             mock.patch.object(Path, "read_text", return_value="current-boot"):
            self.assertTrue(jobs._pid_reused(9, "linux:prior-boot:123"))

    def test_e27_macos_boot_mismatch_and_cross_uid_identity(self):
        fake_os = SimpleNamespace(name="posix", getpid=lambda: 2)
        with mock.patch.object(jobs, "os", fake_os), mock.patch.object(jobs.sys, "platform", "darwin"), \
             mock.patch.object(jobs, "process_alive", return_value=False), \
             mock.patch.object(jobs, "_darwin_kernel_start_time", return_value=(200, 15), create=True):
            self.assertTrue(jobs._pid_reused(9, "darwin:100:7"))
            self.assertFalse(jobs._pid_reused(9, "darwin:193:0"))
        with mock.patch.object(jobs, "os", fake_os), mock.patch.object(jobs.sys, "platform", "darwin"), \
             mock.patch.object(Path, "is_file", return_value=False), \
             mock.patch.object(jobs, "_darwin_bsdinfo", return_value=(None, errno.EPERM), create=True), \
             mock.patch.object(jobs, "_darwin_kernel_start_time", return_value=(200, 15), create=True):
            self.assertEqual(jobs.capture_process_identity(9), "darwin:200:15")

    def test_e27_windows_boot_proves_inaccessible_identity_was_from_prior_boot(self):
        fake_os = SimpleNamespace(name="nt", getpid=lambda: 2)
        with mock.patch.object(jobs, "os", fake_os), mock.patch.object(jobs, "process_alive", return_value=True), \
             mock.patch.object(jobs, "capture_process_identity", return_value="inaccessible"), \
             mock.patch.object(processes, "windows_boot_filetime", return_value=700_000_000, create=True):
            self.assertTrue(jobs._pid_reused(9, "win:5"))
            self.assertFalse(jobs._pid_reused(9, "win:699999999"))

    def test_e28_macos_zombie_probes_treat_esrch_and_szomb_as_dead(self):
        kill = mock.Mock()
        info = struct.pack("=II", 0, 5) + bytes(128)
        with mock.patch.object(jobs, "os", SimpleNamespace(name="posix", kill=kill)), \
             mock.patch.object(jobs, "_DEFAULT_OS_KILL", kill, create=True), \
             mock.patch.object(jobs.sys, "platform", "darwin"), \
             mock.patch.object(jobs, "_darwin_bsdinfo", side_effect=[(None, errno.ESRCH), (info, 0), (None, errno.EPERM)],
                               create=True):
            self.assertFalse(jobs.process_alive(9))
            self.assertFalse(jobs.process_alive(9))
            self.assertTrue(jobs.process_alive(9))

    def test_e29_orphan_leader_exit_during_identification_rechecks_group_and_lock(self):
        fake_os = SimpleNamespace(name="posix", getpid=lambda: 2, getpgrp=lambda: 3, kill=mock.Mock(), killpg=mock.Mock())
        with mock.patch.object(jobs, "os", fake_os), \
             mock.patch.object(jobs, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)), \
             mock.patch.object(jobs, "_pid_reused", return_value=False), \
             mock.patch.object(jobs, "_pid_identity_matches", return_value=False), \
             mock.patch.object(jobs, "process_alive", side_effect=[True, False, False]), \
             mock.patch.object(jobs, "_posix_group_alive", return_value=True), \
             mock.patch.object(jobs, "_verify_posix_lock_group_ownership", return_value=True), \
             mock.patch.object(jobs, "_signal_posix_group", side_effect=ProcessLookupError) as group_signal:
            jobs._terminate_verified_orphan(9, "identity")
        group_signal.assert_called_once_with(9, 15)
        fake_os.kill.assert_not_called()

    def test_e30_posix_worker_lock_detects_replaced_inode_after_flock(self):
        lock_path = self.out / "inputs/worker.lock"
        lock_path.touch()
        other = self.out / "inputs/old.lock"
        other.touch()
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix"})
        fake_fcntl = SimpleNamespace(flock=mock.Mock(), LOCK_EX=2, LOCK_NB=4)
        with mock.patch.object(jobs, "os", fake_os), mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}), \
             mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), \
             mock.patch.object(control, "open_safe_posix_worker_lock", side_effect=lambda *_a, **_kw: os.open(other, os.O_RDWR)):
            with self.assertRaisesRegex(OSError, "Worker lock was replaced"):
                with jobs._acquire_posix_worker_lock(self.out):
                    self.fail("stale inode acquired")

    def test_e31_unkeyed_interrupted_record_keeps_unreadable_lock_then_backfills_summary(self):
        runner = self.runner()
        record = self.register(runner, status="interrupted")
        with mock.patch.object(jobs, "probe_worker_lock", return_value="unreadable"):
            self.assertEqual(runner._record_owns_live_process(record), (True, "job"))
        with mock.patch.object(jobs, "probe_worker_lock", return_value="unlocked"):
            self.assertEqual(runner._record_owns_live_process(record), (False, None))
        self.assertIn("has_unsettled_tasks", record)
        self.assertIn("state_unreadable", record)
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix"})
        with mock.patch.object(jobs, "os", fake_os), \
             mock.patch.object(jobs, "probe_worker_lock", return_value="unreadable"), \
             mock.patch.object(Path, "exists", side_effect=PermissionError):
            self.assertEqual(runner._record_owns_live_process(record), (False, None))
        has_symlink_ancestor = control._has_symlink_ancestor

        def deny_output_access(path):
            if Path(path) == self.out:
                raise PermissionError(errno.EACCES, "output directory is unreadable", path)
            return has_symlink_ancestor(path)

        with mock.patch.object(jobs, "probe_worker_lock", return_value="unreadable"), \
             mock.patch.object(jobs, "_probe_output_dir_state", return_value="unreadable") as probe, \
             mock.patch.object(control, "_has_symlink_ancestor", side_effect=deny_output_access):
            with self.assertRaisesRegex(jobs.JobControlStateError, "job_delete_active"):
                runner.delete("job", force=True, acknowledge_unsettled=True)
            probe.assert_called_once_with(self.out)

    def test_e32_json_depth_is_bounded_in_provider_and_optional_delete(self):
        app = self.app()
        too_deep = '{"a":' + "[" * 64 + "0" + "]" * 64 + "}"
        with self.assertRaises(server.JSONNestingError):
            app.json.loads(too_deep)
        with self.assertRaises(server.JSONNestingError):
            app.json.loads("]" * 100 + "[" * 70)
        quoted = "\\" + '"' + "[" * 500
        self.assertEqual(app.json.loads(json.dumps({"text": quoted})), {"text": quoted})
        with mock.patch.object(app.extensions["jobs"], "delete", side_effect=AssertionError("delete called")):
            response = app.test_client().delete("/api/jobs/job", headers=HEADERS, content_type="application/json",
                                                data=too_deep)
        self.assertEqual((response.status_code, response.json["code"]), (400, "request_json_invalid"))

    def test_e33_reference_route_catches_validation_exit_from_reference_planner(self):
        client = self.app().test_client()
        with mock.patch.object(film, "refs", side_effect=SystemExit("too many references")):
            response = client.get("/api/jobs/job/frames/s1-1/references/0")
        self.assertEqual(response.status_code, 400)
        self.assertIn("too many references", response.json["error"])

    def test_e34_remote_drive_and_verbatim_junction_rejected_before_io(self):
        app = self.app()
        with mock.patch.object(server, "_is_windows", return_value=True), \
             mock.patch.object(server, "_is_windows_remote_drive", return_value=True, create=True), \
             mock.patch.object(server, "_has_unsafe_windows_reparse_ancestor",
                               side_effect=AssertionError("touched remote path")) as ancestor:
            response = app.test_client().post("/api/jobs/job/open-folder", headers=HEADERS)
            self.assertEqual((response.status_code, response.json["code"]), (400, "open_folder_unsafe_target"))
            ancestor.assert_not_called()
            self.assertIsNone(server._parse_safe_windows_reparse_target(r"\\?\Z:\out", self.out))
        kernel = mock.Mock()
        kernel.GetDriveTypeW.return_value = 4
        with self.assertRaises(server._UnsafeExplorerPath):
            server._open_pinned_windows_explorer(r"Z:\out", kernel)
        kernel.CreateFileW.assert_not_called()

    def test_e34_checks_drive_type_for_local_spelling(self):
        fake_os = SimpleNamespace(**{**vars(os), "name": "nt"})
        kernel = mock.Mock()
        with mock.patch.object(server, "os", fake_os), mock.patch.object(ctypes, "WinDLL", return_value=kernel, create=True):
            for drive_type, remote in ((4, True), (3, False)):
                with self.subTest(drive_type=drive_type):
                    kernel.GetDriveTypeW.return_value = drive_type
                    self.assertIs(server._is_windows_remote_drive(r"Z:\out"), remote)
                    expected = None if remote else Path(r"Z:\out")
                    self.assertEqual(server._parse_safe_windows_reparse_target(r"Z:\out", self.out), expected)
                    kernel.GetDriveTypeW.assert_called_with("Z:\\")
