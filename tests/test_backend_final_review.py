import errno
import io
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from unittest import mock

from h3ref import colab_runtime, comfy, control, film, frames, media, rewrite, rh
try:
    from tests.test_job_pause_stop import _sample_film
except ImportError:
    from test_job_pause_stop import _sample_film
from workbench import demo, inputs, jobs, segments, storyboard
from workbench.i18n import message
from workbench.server import create_app


WORKBENCH_HEADERS = {"X-Workbench": "1"}
CAN_INSPECT_PROCESS_GROUP = sys.platform == "darwin" or sys.platform.startswith("linux")


class BackendFinalReview(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out = self.root / "output"
        (self.out / "inputs").mkdir(parents=True)
        self.runner = jobs.Jobs(self.root, self.root / "storage")
        self.addCleanup(self.runner.close)
        self.script = _sample_film(self.root, shots=4)
        for index, shot in enumerate(self.script["shots"]):
            shot.update(start=index * 6, end=(index + 1) * 6)

    def write_json(self, relative, payload):
        path = self.out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def register_job(self, *, kind="film", operation="pipeline", status="paused", demo=False, frame_mode="shot"):
        request = dict(kind=kind, demo=demo, output_dir=str(self.out), operation=operation, lang="en")
        if kind == "film":
            request.update(film=self.script, frames=frame_mode)
            self.write_json("inputs/film.json", self.script)
        else:
            request.update(prompt="Walk.", seconds=6, aspect="9:16", images=[])
        self.write_json("inputs/request.json", request)
        record = dict(id="job", created_at="2026-12-04T00:00:00+00:00", operation_id="operation",
                      status=status, error=None, **{k: request[k] for k in ("kind", "operation", "output_dir", "lang", "demo")})
        self.runner.records["job"] = record
        self.runner.save(record)
        return request, record

    def workbench_client(self):
        app = create_app(self.runner.storage, self.root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        return app.test_client()

    @contextmanager
    def external_cli_lock(self):
        script = """
import os, sys
from pathlib import Path
from h3ref import film

os.environ.pop("H3_WORKBENCH_WORKER", None)
with film.hold_posix_worker_lock(Path(sys.argv[1])):
    print("ready", flush=True)
    sys.stdin.read()
"""
        with subprocess.Popen(
            [sys.executable, "-c", script, str(self.out)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        ) as cli:
            try:
                readable, _, _ = select.select([cli.stdout], [], [], 5)
                self.assertTrue(readable, "CLI did not acquire the lock")
                self.assertEqual(cli.stdout.readline(), b"ready\n")
                yield
            finally:
                cli.stdin.close()
                try:
                    cli.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    cli.kill()
                    cli.wait(timeout=5)

    def start_leaderless_group(self, *, hold_workbench_lock, operation_id="operation"):
        script = """
import fcntl, os, subprocess, sys
from pathlib import Path
from h3ref import control

with_lock = sys.argv[2] == "True"
if with_lock:
    fd = control.open_safe_posix_worker_lock(Path(sys.argv[1]), create=True)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    pid = os.getpid()
    control.write_posix_worker_lock_meta(fd, {
        "source": "workbench", "operation_id": sys.argv[3], "pid": pid, "pgid": pid,
    })
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                 pass_fds=(fd,) if with_lock else ())
"""
        leader = subprocess.Popen(
            [sys.executable, "-c", script, str(self.out), str(hold_workbench_lock), operation_id],
            start_new_session=True,
        )

        def stop_test_group():
            try:
                os.killpg(leader.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            leader.wait(timeout=5)

        self.addCleanup(stop_test_group)
        self.assertEqual(leader.wait(timeout=5), 0)
        self.assertFalse(jobs.process_alive(leader.pid))
        self.assertTrue(jobs._posix_group_alive(leader.pid))
        return leader.pid

    def staged_segment(self, staged, *, superseded=False):
        pending = dict(number=1, revision="a" * 32, previous={"revision": "previous"}, prompt="original")
        path = self.write_json("inputs/segment-edit.json", pending)
        self.write_json(f"inputs/segment-{pending['revision']}/state.json", {"segs": {"0": staged}})
        self.write_json("state.json", {"segs": {"0": {"revision": "new" if superseded else "previous"}}})
        return path

    def test_r5p1_pending_edit_cost_visible_until_committed(self):
        _, record = self.register_job()
        revision = "new"
        path = self.staged_segment({"cny": 3.25, "run_s": 8.5})
        frame_edit = {"key": "s1-1", "revision": revision, "cny": 0.5}
        self.write_json("inputs/frame-edit.json", frame_edit)
        state = {"frames": {"s1-1": {"cny": 1.0}}, "segs": {"0": {"revision": "previous", "cny": 2.0}}}
        self.write_json("state.json", state)
        first = self.runner.snapshot("job", include_logs=False)
        self.assertEqual(first["cost"], {"frames_cny": 1.5, "video_cny": 5.25,
                                         "total_cny": 6.75, "gpu_seconds": 8.5})
        self.assertTrue(first["billing_complete"])
        self.assertEqual(self.runner._compute_disk_summary(record)["cost_cny"], 6.75)
        state["frames"]["s1-1"].update(revision=revision, cny=1.5)
        state["segs"]["0"].update(revision=json.loads(path.read_text())["revision"], cny=5.25, run_s=8.5)
        self.write_json("state.json", state)
        self.assertEqual(self.runner.snapshot("job", include_logs=False)["cost"], first["cost"])
        self.assertEqual(self.runner._compute_disk_summary(record)["cost_cny"], 6.75)

    def test_r5p1_pending_frame_file_requires_billing(self):
        self.write_json("state.json", {"frames": {}, "segs": {}})
        self.write_json("inputs/frame-edit.json", {"revision": "file-rev", "key": "s1-1"})
        self.assertTrue(jobs._pending_edits_billing_complete(self.out, {}))
        (self.out / "inputs/frame-file-rev.png").write_bytes(b"pixels")
        self.assertFalse(jobs._pending_edits_billing_complete(self.out, {}))
        self.write_json("inputs/frame-edit.json", {"revision": "../invalid", "cny": 1})
        self.assertFalse(jobs._pending_edits_billing_complete(self.out, {}))

    def test_r5p1_offline_snapshot_preserves_and_validates_cost(self):
        _, record = self.register_job(kind="one", status="succeeded")
        record.update(output_dir=str(self.root / "offline"), has_unsettled_tasks=False, state_unreadable=False,
                      billing_complete=True, cost_cny=4.5)
        result = self.runner.snapshot("job", include_logs=False)
        self.assertEqual((result["cost_cny"], result["cost"]["total_cny"], result["cost"]["video_cny"]), (4.5, 4.5, 4.5))
        for raw in (True, "bad", -3, float("nan")):
            with self.subTest(raw=raw):
                record["cost_cny"] = raw
                result = self.runner.snapshot("job", include_logs=False)
                self.assertTrue(result["state_unreadable"])
                self.assertFalse(result["billing_complete"])
                self.assertEqual(result["cost_cny"], 0)

    def test_r5p1_offline_delete_rejects_corrupt_cost(self):
        _, record = self.register_job(kind="one", status="succeeded")
        record.update(output_dir=str(self.root / "offline"), has_unsettled_tasks=False, state_unreadable=False, cost_cny=True)
        with self.assertRaises(jobs.DeleteBlockedError):
            self.runner.delete("job")

    def test_r5p1_corrupt_progress_does_not_crash_summaries(self):
        _, record = self.register_job(kind="one", status="succeeded")
        record.update(output_dir=str(self.root / "offline"), title="job", has_unsettled_tasks=False,
                      state_unreadable=False, billing_complete=True, frames_total=[], progress_summary={"clips": "bad"})
        self.assertIsNone(self.runner._persisted_summary_from_record(record))
        item, = self.runner.summaries()
        self.assertTrue(item["state_unreadable"])
        self.assertEqual(item["progress"]["clips"], 0)
        self.assertTrue(self.runner.snapshot("job", include_logs=False)["state_unreadable"])

    def test_r5p1_drifted_locked_frame_blocks_unrelated_retrieval(self):
        request, record = self.register_job(operation="frames")
        self.write_json("state.json", {"frames": {"s1-1": {"task": "paid-batch"}}, "segs": {}})
        self.write_json("inputs/frame-edit.json", {"key": "s1-2", "task": "paid-manual"})
        result = self.runner.snapshot("job", include_logs=False)
        self.assertNotEqual(result["recovery_action"], "retrieve_only")
        self.assertEqual(result["blocking_target"], {"kind": "frame", "key_or_number": "s1-2"})
        record["operation"] = "frame"
        self.write_json("inputs/request.json", request | {"operation": "frame"})
        self.write_json("inputs/frame-edit.json", {"key": "s1-2", "task": "paid-manual", "submission_unlocked": True})
        self.assertNotEqual(self.runner.snapshot("job", include_logs=False)["recovery_action"], "retrieve_only")

    def test_r5p1_taskless_staged_clip_can_be_retrieved(self):
        request, _ = self.register_job(operation="segment")
        path = self.staged_segment({"cny": 1})
        revision = json.loads(path.read_text())["revision"]
        clip = self.out / "inputs" / f"segment-{revision}" / "clips" / "seg1.mp4"
        clip.parent.mkdir()
        clip.write_bytes(b"downloaded")
        request.update(segment=1, segment_revision=revision)
        self.assertTrue(segments.edit_retrievable(request, segments.read_context(request)))

    def test_r5p1_locked_frame_disables_segment_resume_button(self):
        request, _ = self.register_job(operation="segment")
        path = self.staged_segment({"task": "paid-segment"})
        request.update(segment=1, segment_revision=json.loads(path.read_text())["revision"])
        self.write_json("inputs/request.json", request)
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "downloaded": True})
        result = self.runner.snapshot("job", include_logs=False)
        self.assertFalse(result["can_resume_video"])
        self.assertEqual(result["recovery_action"], "retrieve_only")

    def test_r5p1_unreadable_segment_cards_disable_mutations(self):
        self.register_job(frame_mode="none")
        self.write_json("state.json", {"segs": {"0": {"cny": -1}}})
        review = self.runner.snapshot("job", include_logs=False)["review"]
        self.write_json("inputs/review.json", {"confirmed_version": review["version"]})
        result = self.runner.snapshot("job", include_logs=False)
        self.assertTrue(result["state_unreadable"])
        self.assertTrue(result["segments"])
        for card in result["segments"]:
            self.assertFalse(card["can_regenerate"])
            self.assertFalse(card["can_rewrite"])

    def test_r5p1_same_operation_restart_keeps_companion_state(self):
        request, record = self.register_job(operation="frames")
        prior_id = record["operation_id"]
        prior_request = (self.out / "inputs/request.json").read_bytes()
        write = control.atomic_write_bytes_safe

        def fail_restore(path, content):
            if Path(path).name == "request.json" and content == prior_request:
                raise OSError("rollback failed")
            return write(path, content)

        with mock.patch.object(control, "atomic_write_bytes_safe", side_effect=fail_restore), mock.patch.object(
            control, "safe_unlink_child", side_effect=OSError("publication failed")
        ):
            with self.assertRaisesRegex(OSError, "publication failed"):
                self.runner.restart(record, request | {"frames": "none"}, {}, unlink_inputs=("unused.json",))
        self.assertNotEqual(record["operation_id"], prior_id)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(json.loads((self.out / "inputs/request.json").read_text())["frames"], "none")
        self.assertTrue((self.out / "state.json").exists())

    def test_r5p1_uncertain_restart_settles_only_memory(self):
        request, record = self.register_job()
        publication_failed = False
        read, write = control.safe_read_child_bytes, control.atomic_write_bytes_safe

        def fail_publish(*_):
            nonlocal publication_failed
            publication_failed = True
            raise OSError("publication failed")

        def fail_restore(path, content):
            if publication_failed and Path(path).name == "request.json":
                raise OSError("rollback failed")
            return write(path, content)

        def fail_verify(parent, name, **kwargs):
            if publication_failed and name == "request.json":
                raise OSError("read failed")
            return read(parent, name, **kwargs)

        with mock.patch.object(control, "safe_unlink_child", side_effect=fail_publish), mock.patch.object(
            control, "atomic_write_bytes_safe", side_effect=fail_restore
        ), mock.patch.object(control, "safe_read_child_bytes", side_effect=fail_verify):
            with self.assertRaisesRegex(OSError, "publication failed"):
                self.runner.restart(record, request | {"operation": "frames"}, {}, unlink_inputs=("unused.json",))
        self.assertEqual(record["status"], "failed")
        self.assertTrue(record["state_unreadable"])
        self.assertFalse(self.runner.has_active_work())
        self.runner.available()
        with self.assertRaises(jobs.JobControlStateError):
            self.runner.pause("job")
        with self.assertRaises(jobs.JobControlStateError):
            self.runner.stop("job")
        saved = json.loads((self.runner.storage / "jobs/job.json").read_text())
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["error_code"], "rollback_failed")
        self.assertEqual(saved["restart_prev_operation"], "pipeline")

    def test_r5p1_prefill_rejects_missing_or_invalid_saved_fields(self):
        request, _ = self.register_job(kind="one")
        client = self.workbench_client()
        for candidate in ({}, {"prompt": None}, {"seconds": 16}, {"seconds": 6.5}, {"aspect": "bad"}):
            with self.subTest(candidate=candidate):
                self.write_json("inputs/request.json", request | candidate if candidate else {})
                response = client.get("/api/jobs/job/prefill")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json["code"], "job_prefill_corrupt")

    def test_r5p1_downgrade_rejects_unknown_status(self):
        from scripts import prepare_downgrade

        _, record = self.register_job(kind="one", status="succeeded")
        for status in (None, [], {}, "unknown"):
            with self.subTest(status=status):
                record["status"] = status
                self.runner.save(record)
                _, _, blockers = prepare_downgrade.prepare_downgrade(self.runner.storage, dry_run=True)
                self.assertTrue(any("invalid status" in blocker for blocker in blockers), blockers)

    def test_r5p1_downgrade_uses_confined_worker_lock_probe(self):
        from scripts import prepare_downgrade

        self.register_job(kind="one", status="succeeded")
        self.write_json("state.json", {})
        lock_path = self.out / "inputs/worker.lock"
        lock_path.touch()
        exists = Path.exists

        def reject_raw_lock_probe(path):
            if path == lock_path:
                raise AssertionError("worker.lock requires a confined probe")
            return exists(path)

        with mock.patch.object(Path, "exists", reject_raw_lock_probe):
            _, _, blockers = prepare_downgrade.prepare_downgrade(self.runner.storage, dry_run=True)
        self.assertEqual(blockers, [])

    def test_r5p1_log_cursor_updates_only_for_successful_append(self):
        _, record = self.register_job(kind="one")
        log = self.runner.storage / "jobs/job.log"
        self.runner.append_job_log("job", "[WARN] first\n")
        self.assertEqual(record["log_alert_offset"], log.stat().st_size)
        offset = record["log_alert_offset"]
        seq = record["log_alert_seq"]
        self.runner.append_job_log("job", "")
        self.assertEqual(record["log_alert_offset"], offset)
        with mock.patch.object(self.runner, "_open_safe_log_fd", side_effect=OSError("disk unavailable")):
            self.runner.append_job_log("job", "[ERROR] lost\n")
        self.assertEqual((record["log_alert_offset"], record["log_alert_seq"]), (offset, seq))

    def test_r5p1_film_reference_nesting_uses_dialogue_problem(self):
        from workbench import server

        client = self.workbench_client()
        with mock.patch.object(server.DefaultJSONProvider, "loads", side_effect=RecursionError):
            response = client.post("/api/film/references", json={"film": {}}, headers=WORKBENCH_HEADERS)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["code"], "dialogue_request_json")

    def test_r5p1_macos_artifact_uses_canonical_root(self):
        from workbench import server

        self.register_job(kind="one", status="succeeded")
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"clip")
        client = self.workbench_client()
        alias = self.out.with_name(self.out.name.upper())
        if not alias.is_dir():
            # Model the same directory identity on a case-sensitive test volume.
            alias.mkdir()
            (alias / clip.name).write_bytes(clip.read_bytes())
        client.application.extensions["jobs"].records["job"]["output_dir"] = str(alias)
        samefile = Path.samefile

        def same_directory(path, other):
            return (path == self.out.resolve() and Path(other) == alias.resolve()) or samefile(path, other)

        with mock.patch.object(server.sys, "platform", "darwin"), mock.patch.object(
            Path, "samefile", same_directory
        ), mock.patch.object(segments, "visible_file", return_value=clip.resolve()), mock.patch.object(
            segments, "file_version", return_value=None
        ):
            response = client.get("/api/jobs/job/files/clip.mp4")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"clip")
        response.close()

    @unittest.skipIf(os.name == "nt", "POSIX artifact traversal")
    def test_r5p2_macos_artifact_opens_the_normalized_root_without_resolving(self):
        from workbench import server

        self.register_job(kind="one", status="succeeded")
        (self.out / "clip.mp4").write_bytes(b"clip")
        client = self.workbench_client()
        opened = []
        real_open = control.open_safe_regular_file
        real_resolve = Path.resolve
        normalized = control._normalize_platform_root_alias(self.out)
        # Use a distinct lexical spelling so the descriptor-opening boundary can
        # distinguish the configured root from the result of resolve().
        alias = self.out.parent / "alternate" / ".." / self.out.name
        alias.parent.parent.mkdir()

        def record_open(root, relative):
            if relative == Path("clip.mp4"):
                opened.append(root)
            return real_open(root, relative)

        def resolve(path, *args, **kwargs):
            if path == self.out:
                return alias
            return real_resolve(path, *args, **kwargs)

        with mock.patch.object(server.sys, "platform", "darwin"), mock.patch.object(
            Path, "resolve", resolve
        ), mock.patch.object(segments, "visible_file", return_value=normalized / "clip.mp4"), mock.patch.object(
            segments, "file_version", return_value=None
        ), mock.patch.object(control, "open_safe_regular_file", side_effect=record_open):
            response = client.get("/api/jobs/job/files/clip.mp4")
        self.addCleanup(response.close)
        self.assertEqual(opened, [normalized])
        self.assertEqual(response.status_code, 200)

    def test_r5p1_cli_subtitle_and_assembly_use_confined_clips(self):
        request, _ = self.register_job(frame_mode="none")
        job = film.Job(self.out)
        (self.out / "clips").mkdir()
        clips = []
        for segment in film.plan(self.script["shots"]):
            idx = segment["idx"]
            clip = job.dir / "clips" / f"seg{idx + 1}.mp4"
            clip.write_bytes(b"clip")
            clips.append(clip)
            job.put("segs", str(idx), file="stale-record-path", cny=1)
        with mock.patch.object(film, "stage_frames", return_value=[]), mock.patch.object(
            film.media, "join"
        ) as join, mock.patch.object(film, "report"):
            film.run(self.out, self.out / "inputs/film.json", request["frames"], drain_only=True)
        self.assertEqual(join.call_args.args[0], clips)
        script = {**self.script, "speech": "en"}
        script["shots"][0]["line"] = "Hello."
        with mock.patch.object(film.config, "SUBTITLE_CHECKS_ENABLED", True), mock.patch.object(
            film.check, "subtitles", return_value={"checked": True}
        ) as subtitles:
            film.stage_check(job, script, film.plan(script["shots"]))
        self.assertEqual([call.args[0] for call in subtitles.call_args_list], clips)

    def test_r5p1_locale_fallback_handles_legacy_frame_edit(self):
        request, record = self.register_job(operation="frame")
        request.pop("lang")
        record.pop("lang")
        self.write_json("inputs/request.json", request)
        self.write_json("state.json", {"frames": {}, "segs": {}})
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "revision": "draft", "submission_unlocked": True})
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch"):
            self.runner.resume("job", {})
        state = json.loads((self.out / "state.json").read_text())
        self.assertEqual(state["frames"]["s1-1"]["error"], message("frame_submission_unlocked", "en"))

    def test_r5p1_redownload_preserves_cumulative_manual_frame_billing(self):
        self.register_job()
        planned = film.plan(self.script["shots"])
        pictures = {segment["idx"]: film.refs(self.script, segment, "shot") for segment in planned}
        job = film.Job(self.out)
        job.put("frames", "s1-1", revision="edit", file="prior.png", task="paid", cny=5.5, billing_complete=False)

        def download(prompt, references, aspect, out, **kwargs):
            out.write_bytes(b"frame")
            return 0.25

        with mock.patch.object(frames, "draw", side_effect=download), self.assertRaises(control.JobPaused):
            film.stage_frames(job, self.script, planned, pictures, drain_only=True, resume_tasks=True)
        saved = job.state["frames"]["s1-1"]
        self.assertEqual(saved["cny"], 5.5)
        self.assertFalse(saved["billing_complete"])

    def test_r5p2_fresh_batch_redraw_adds_charge_and_clears_manual_revision(self):
        self.register_job()
        planned = film.plan(self.script["shots"])
        pictures = {segment["idx"]: film.refs(self.script, segment, "shot") for segment in planned}
        job = film.Job(self.out)
        job.put("frames", "s1-1", revision="manual", file="old.png", cny=5.5, billing_complete=False)

        def download(prompt, references, aspect, out, **kwargs):
            out.write_bytes(b"new frame")
            return 0.25

        with mock.patch.object(frames, "draw", side_effect=download):
            film.stage_frames(job, self.script, planned, pictures, optimize_storyboard=False)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertEqual(saved["cny"], 5.75)
        self.assertFalse(saved["billing_complete"])
        self.assertIsNone(saved.get("revision"))

    def test_r5p2_drain_frame_edit_requires_valid_image_and_accepted_task(self):
        from PIL import Image

        request, _ = self.register_job(operation="frame", frame_mode="none")
        request["drain_only"] = True
        path = self.out / "inputs/frame-valid.png"
        for task, valid_image in (("paid", False), (None, True)):
            with self.subTest(task=task, valid_image=valid_image):
                self.write_json("inputs/frame-edit.json", {"revision": "valid", "task": task})
                if valid_image:
                    Image.new("RGB", (1, 1)).save(path)
                else:
                    path.write_bytes(b"\x89PNG\r\n\x1a\n")
                with self.assertRaisesRegex(jobs.InputError, "^keys$") as error:
                    inputs.preflight(request, {})
                self.assertEqual(error.exception.values["names"], "APIMART_API_KEY")

    def test_r5p2_batch_drain_requires_provider_for_pending_frame_with_previous_file(self):
        request, _ = self.register_job(operation="frames")
        request["drain_only"] = True
        self.write_json("state.json", {"frames": {"s1-1": {
            "task": "paid", "file": "previous.png", "error": "interrupted",
        }}})
        frame = self.out / "frames/s1-1.png"
        frame.parent.mkdir()
        frame.write_bytes((self.root / "board.png").read_bytes())
        with self.assertRaisesRegex(jobs.InputError, "^keys$") as error:
            inputs.preflight(request, {})
        self.assertEqual(error.exception.values["names"], "APIMART_API_KEY")

    def test_r5p2_unlock_frame_uses_supported_locale_for_legacy_record(self):
        _, record = self.register_job(operation="frames")
        record["lang"] = "invalid"
        unknown = {"submission_unknown": True}
        self.write_json("state.json", {"frames": {"s1-1": unknown}, "segs": {}})
        unlock = storyboard.frame_unlock_token("s1-1", state_record=unknown, pending_record={})
        self.runner.unlock_frame("job", "s1-1", unlock)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["error"], message("frame_submission_unlocked", "en"))

    def test_r5p2_resume_failed_sibling_uses_supported_locale(self):
        _, record = self.register_job(operation="frame")
        record["lang"] = None
        self.write_json("inputs/frame-edit.json", {
            "key": "s1-1", "prompt": "Discarded frame", "task": "frame-failed", "task_failed": True,
        })
        self.write_json("state.json", {"frames": {}, "segs": {"1": {"task": "paid"}}})
        with mock.patch("shutil.which", return_value="/bin/tool"), mock.patch.object(self.runner, "launch"):
            self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only")
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["error"],
                         message("frame_task_failed", "en", task="frame-failed", reason=""))

    def test_r5p2_frame_edit_failed_sibling_uses_supported_locale(self):
        _, record = self.register_job(operation="frames", status="succeeded")
        record["lang"] = ""
        self.write_json("inputs/frame-edit.json", {
            "key": "s1-2", "prompt": "Discarded frame", "task": "frame-failed", "task_failed": True,
        })
        self.write_json("state.json", {"frames": {}, "segs": {}})
        frame = self.out / "frames/s1-1.png"
        frame.parent.mkdir()
        frame.write_bytes((self.root / "board.png").read_bytes())
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch"):
            self.runner.edit_frame("job", "s1-1", "New prompt", {})
        self.assertEqual(film.Job(self.out).state["frames"]["s1-2"]["error"],
                         message("frame_task_failed", "en", task="frame-failed", reason=""))

    def test_r5p2_online_snapshot_replaces_stale_summary_cost(self):
        _, record = self.register_job(kind="one", status="succeeded")
        record["cost_cny"] = float("inf")
        self.write_json("state.json", {"cny": 1.25})
        one = self.runner.snapshot("job", include_logs=False)
        with self.subTest(kind="one"):
            self.assertEqual(one["cost_cny"], 1.25)
        _, record = self.register_job()
        record["cost_cny"] = float("nan")
        (self.out / "inputs/request.json").write_text("{", encoding="utf-8")
        broken = self.runner.snapshot("job", include_logs=False)
        self.assertTrue(broken["state_unreadable"])
        with self.subTest(kind="film"):
            self.assertEqual(broken["cost_cny"], 0.0)

    def test_r5p2_film_billing_fails_closed_for_unreadable_output(self):
        (self.out / "clips/seg1.mp4").mkdir(parents=True)
        self.assertFalse(jobs._film_billing_complete(self.out, {}, {}))

    def test_r5p2_pending_segment_billing_fails_closed_for_unreadable_output(self):
        path = self.staged_segment({"cny": 2, "run_s": 9})
        revision = json.loads(path.read_text(encoding="utf-8"))["revision"]
        (self.out / "inputs" / f"segment-{revision}" / "clips/seg1.mp4").mkdir(parents=True)
        state = json.loads((self.out / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(jobs._pending_edit_billing(self.out, state), (False, 0.0, 0.0, 0.0))

    def test_r5p2_one_snapshot_and_summary_fail_closed_for_unreadable_output(self):
        _, record = self.register_job(kind="one", status="succeeded")
        self.write_json("state.json", {"file": "clip.mp4", "cny": 1.25})
        (self.out / "clip.mp4").mkdir()
        with self.subTest(surface="snapshot"):
            self.assertFalse(self.runner.snapshot("job", include_logs=False)["billing_complete"])
        with self.subTest(surface="summary"):
            self.assertFalse(self.runner._compute_disk_summary(record)["billing_complete"])

    def test_r5p2_segment_publish_and_retry_keep_cumulative_cost_and_clear_phase(self):
        request, _ = self.register_job(operation="segment", frame_mode="none")
        previous = {"revision": "previous", "cny": 2.5, "run_s": 8.25, "coins": 10, "billing_complete": False}
        path = self.staged_segment({"task": "paid", "file": "clips/seg1.mp4", "cny": 1.25, "run_s": 4.5,
                                    "coins": 20, "phase": "tail", "error_code": "old", "error": "interrupted"})
        pending = json.loads(path.read_text(encoding="utf-8"))
        pending["previous"] = previous
        self.write_json("inputs/segment-edit.json", pending)
        self.write_json("state.json", {"frames": {}, "segs": {"0": previous}})
        request.update(segment=1, segment_revision=pending["revision"], drain_only=True)
        self.write_json("inputs/request.json", request)
        stage_dir = self.out / "inputs" / f"segment-{pending['revision']}"
        (stage_dir / "clips").mkdir()
        (stage_dir / "clips/seg1.mp4").write_bytes(b"media")

        def snapshot_cost():
            result = self.runner.snapshot("job", include_logs=False)
            return result["cost"], result["billing_complete"]

        baseline = ({"frames_cny": 0.0, "video_cny": 3.75, "total_cny": 3.75, "gpu_seconds": 12.75}, False)
        self.assertEqual(snapshot_cost(), baseline)
        with mock.patch.object(media, "duration", return_value=6), mock.patch.object(
            media, "last_frame", side_effect=lambda _, tail: tail.write_bytes(b"tail")
        ), mock.patch.object(segments, "reconcile_pending_prompt_rewrite", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                segments._regenerate(request)
        self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["publishing"])
        interrupted_cost = snapshot_cost()
        segments._regenerate(request)
        with self.subTest("cumulative cost"):
            self.assertEqual(interrupted_cost, baseline)
            self.assertEqual(snapshot_cost(), baseline)
            self.assertEqual(film.Job(self.out).state["segs"]["0"]["coins"], 30)
        for directory in (stage_dir, self.out):
            with self.subTest(directory=directory):
                saved = film.Job(directory).state["segs"]["0"]
                self.assertNotIn("phase", saved)
                self.assertNotIn("error_code", saved)
                self.assertIsNone(saved["error"])

    def test_r5p2_downgrade_requires_safe_nonempty_tail_for_live_and_staged_segments(self):
        from scripts import prepare_downgrade as pd

        record = {"status": "succeeded"}
        segments_state = {"0": {"task": "paid", "cny": 1.25, "phase": "tail"}}
        for staged in (False, True):
            if staged:
                self.write_json("state.json", {})
                revision = "a" * 32
                self.write_json("inputs/segment-edit.json", {"number": 1, "revision": revision, "previous": {}})
                state = self.write_json(f"inputs/segment-{revision}/state.json", {"segs": segments_state})
            else:
                state = self.write_json("state.json", {"segs": segments_state})
            tail = state.parent / "clips/seg1-last.jpg"
            tail.parent.mkdir()
            tail.with_name("seg1.mp4").write_bytes(b"complete clip")
            for demo in (False, True):
                with self.subTest(staged=staged, demo=demo, tail="missing"), self.assertRaisesRegex(ValueError, "seg1-last.jpg"):
                    pd._inspect_film(self.out, {**record, "demo": demo})
            tail.touch()
            with self.subTest(staged=staged, tail="empty"), self.assertRaisesRegex(ValueError, "seg1-last.jpg"):
                pd._inspect_film(self.out, record)
            tail.unlink()
            tail.mkdir()
            with self.subTest(staged=staged, tail="directory"), self.assertRaisesRegex(ValueError, "seg1-last.jpg"):
                pd._inspect_film(self.out, record)
            tail.rmdir()
            tail.write_bytes(b"complete")
            pd._inspect_film(self.out, record)
            state.write_text(json.dumps({"segs": {"０": segments_state["0"]}}), encoding="utf-8")
            with self.subTest(staged=staged, tail="invalid index"), self.assertRaisesRegex(ValueError, "０"):
                pd._inspect_film(self.out, record)
            tail.with_name("seg1.mp4").unlink()

    def test_r5p2_downgrade_staged_frame_requires_billing_for_paid_jobs_only(self):
        from scripts import prepare_downgrade as pd

        record = {"status": "succeeded"}
        self.write_json("inputs/frame-edit.json", {"revision": "valid"})
        (self.out / "inputs/frame-valid.png").write_bytes((self.root / "board.png").read_bytes())
        with self.assertRaisesRegex(ValueError, "frame-edit.json"):
            pd._inspect_film(self.out, record)
        pd._inspect_film(self.out, {**record, "demo": True})

    def test_r5p2_downgrade_wraps_unsafe_frame_revision_even_in_demo(self):
        from scripts import prepare_downgrade as pd

        self.write_json("inputs/frame-edit.json", {"revision": "../bad"})
        for demo in (False, True):
            with self.subTest(demo=demo), self.assertRaisesRegex(ValueError, "unsafe or unreadable PNG"):
                pd._inspect_film(self.out, {"status": "succeeded", "demo": demo})

    def test_recovered_terminal_segment_releases_pending_edit_lock(self):
        request, _ = self.register_job(frame_mode="none")
        self.staged_segment({"submission_unknown": True, "task": "recovered", "terminal_failed": True, "cny": 0})
        self.assertFalse(segments.pending_edit_locked(request, segments.read_context(request)))
        segments.require_committed_publication(request)

    def test_stdout_reader_start_failure_settles_and_closes_pipe(self):
        request, record = self.register_job(kind="one", status="queued")
        stdout = io.StringIO()
        child = mock.Mock(pid=3456, stdout=stdout)
        real_start = threading.Thread.start

        def start_thread(thread):
            if thread.name.endswith(" (_drain_stdout)"):
                raise RuntimeError("reader unavailable")
            return real_start(thread)

        with mock.patch.object(jobs.subprocess, "Popen", return_value=child), \
             mock.patch.object(jobs, "stop_child"), \
             mock.patch.object(jobs, "stop_posix_descendants_on_exit"), \
             mock.patch.object(threading.Thread, "start", start_thread):
            self.runner.run(record, request, {})
        self.assertEqual(record["status"], "failed")
        self.assertIn("reader unavailable", record["error"])
        self.assertTrue(stdout.closed)
        self.assertNotIn("job", self.runner.children)
        self.assertNotIn("job", self.runner._run_states)
        self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")

    def test_bounded_text_ignores_empty_redactions(self):
        path = self.out / "report.md"
        path.write_bytes(b"example word")
        self.assertEqual(control.safe_read_text_bounded(path, redactions=(b"", b"word")),
                         "example [REDACTED]")

    @unittest.skipUnless(control._supports_posix_dir_fd_ops(), "requires POSIX dir_fd")
    def test_readers_open_artifacts_relative_to_pinned_directory(self):
        self.register_job(kind="one", status="succeeded")
        client = self.workbench_client()
        report = self.out / "report.md"
        report.write_text("report", encoding="utf-8")
        clip = self.out / "clips" / "seg1.mp4"
        clip.parent.mkdir()
        clip.write_bytes(b"sample clip")
        real_open = os.open

        def require_dir_fd(path, flags, *args, **kwargs):
            if Path(path).name in ("report.md", "seg1.mp4") and kwargs.get("dir_fd") is None:
                raise PermissionError("regular file requires a directory descriptor")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", require_dir_fd):
            self.assertEqual(control.safe_read_text_bounded(report), "report")
            response = client.get("/api/jobs/job/files/clips/seg1.mp4")
            with response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b"sample clip")

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process group inspection")
    def test_restart_recovers_pid_from_matching_held_worker_lock(self):
        _, record = self.register_job(kind="one", status="queued")
        pid = self.start_leaderless_group(hold_workbench_lock=True)
        self.assertNotIn("pid", record)
        client = self.workbench_client()
        response = client.post("/api/jobs/job/stop", headers=WORKBENCH_HEADERS,
                               json={"operation_id": "operation", "wait_seconds": 5})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["status"], "stopped")
        self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")
        self.assertFalse(jobs._posix_group_alive(pid))

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process group inspection")
    def test_restart_recovers_pending_stop_without_saved_pid(self):
        self.register_job(kind="one", status="stopping")
        self.start_leaderless_group(hold_workbench_lock=True)
        restarted = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restarted.close)
        run_state = restarted._run_states.get("job")
        if run_state is not None:
            self.assertTrue(run_state.event.wait(5))
        self.assertEqual(restarted.records["job"]["status"], "stopped")
        self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process group inspection")
    def test_missing_pid_does_not_adopt_mismatched_or_unkeyed_lock(self):
        _, record = self.register_job(kind="one", status="queued")
        self.start_leaderless_group(hold_workbench_lock=True, operation_id="other")
        for operation_id in ("operation", ""):
            with self.subTest(operation_id=operation_id):
                record["operation_id"] = operation_id
                self.runner.save(record)
                restarted = jobs.Jobs(self.root, self.runner.storage)
                self.addCleanup(restarted.close)
                restored = restarted.records["job"]
                self.assertNotIn("pid", restored)
                self.assertFalse(jobs._has_terminable_workbench_orphan(restored))

    def test_failed_frame_draft_survives_until_pipeline_restart_is_durable(self):
        self.register_job(operation="frame")
        draft = self.write_json("inputs/frame-edit.json", {"key": "s1-1", "prompt": "p",
                                "task": "frame-failed", "task_failed": True})
        self.write_json("state.json", {"frames": {}, "segs": {"1": {"task": "paid"}}})
        request_path = self.out / "inputs" / "request.json"
        def resume():
            return self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only")

        with mock.patch("shutil.which", return_value="/bin/tool"):
            self.crash_after_restart_save(resume)
            self.assertEqual(json.loads(request_path.read_text())["operation"], "frame")
            self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["failed_prompt"], "p")
            self.assert_crashed_job_retrievable(draft, "frame")

    def crash_after_restart_save(self, start):
        class SimulatedCrash(BaseException):
            pass

        real_save = self.runner.save

        def save_then_crash(record):
            real_save(record)
            if record["status"] == "queued":
                raise SimulatedCrash

        # A process exit would skip the caller's companion-file rollback.
        with mock.patch.object(self.runner, "_rollback_companion_files", return_value=nullcontext()), \
             mock.patch.object(self.runner, "save", side_effect=save_then_crash), \
             mock.patch.object(self.runner, "launch") as launch, self.assertRaises(SimulatedCrash):
            start()
        launch.assert_not_called()

    def assert_crashed_job_retrievable(self, draft, operation):
        restored = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restored.close)
        self.assertEqual(restored.find("job")["operation"], operation)
        with self.subTest(crash="draft"):
            self.assertTrue(draft.is_file())
        with self.subTest(crash="snapshot"):
            self.assertFalse(restored.snapshot("job")["state_unreadable"])
        with self.subTest(crash="retrieve"), mock.patch.object(restored, "launch") as launch:
            restored.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only")
            launch.assert_called_once()

    def test_resume_discards_failed_draft_before_launch_and_snapshot(self):
        self.register_job(operation="frame")
        original = {"prompt": "Original frame"}
        self.write_json("state.json", {"frames": {"s1-1": original}, "segs": {"1": {"task": "paid"}}})
        frame_path = self.out / "frames" / "s1-1.png"
        frame_path.parent.mkdir()
        frame_path.write_bytes((self.root / "board.png").read_bytes())
        draft = self.write_json("inputs/frame-edit.json", {
            "key": "s1-1", "prompt": "Discarded frame", "error": "Draft failed", "previous": original,
        })
        def check_launch(_record, request, _env):
            self.assertEqual(json.loads((self.out / "inputs" / "request.json").read_text()), request)
            self.assertFalse(draft.exists())

        with mock.patch.object(self.runner, "launch", side_effect=check_launch) as launch, \
             mock.patch("shutil.which", return_value="/bin/tool"):
            result = self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test-api-key"}, intent="retrieve_only")
        launch.assert_called_once()
        first_frame = next(frame for frame in result["storyboard"] if frame["key"] == "s1-1")
        self.assertEqual(first_frame["prompt"], "Original frame")
        self.assertIsNone(first_frame["error"])

    def test_resume_rolls_back_when_removing_frame_edit_fails(self):
        _, record = self.register_job(operation="frame")
        draft = self.write_json("inputs/frame-edit.json", {
            "key": "s1-1", "prompt": "Discarded frame", "task": "frame-failed", "task_failed": True,
        })
        state = self.write_json("state.json", {"frames": {}, "segs": {"1": {"task": "paid"}}})
        with mock.patch("shutil.which", return_value="/bin/tool"):
            self.assert_restart_unlink_rolls_back(
                lambda: self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only"),
                record, draft, state,
            )

    def assert_restart_unlink_rolls_back(self, start, record, draft, state):
        request_path = self.out / "inputs" / "request.json"
        review = self.out / "inputs" / "review.json"
        original_files = {p: p.read_bytes() if p.exists() else None for p in (draft, state, request_path, review)}
        record_path = self.runner.storage / "jobs" / "job.json"
        original_record, original_record_bytes = dict(record), record_path.read_bytes()
        real_unlink = control.safe_unlink_child

        def fail_draft_unlink(parent, name, **kwargs):
            if name == draft.name:
                self.assertEqual(json.loads(request_path.read_text())["operation"], "pipeline")
                raise PermissionError("edit is in use")
            real_unlink(parent, name, **kwargs)

        with mock.patch.object(control, "safe_unlink_child", side_effect=fail_draft_unlink), \
             mock.patch.object(self.runner, "launch") as launch, self.assertRaisesRegex(PermissionError, "edit is in use"):
            start()
        launch.assert_not_called()
        for path, original in original_files.items():
            self.assertEqual(path.read_bytes() if path.exists() else None, original, path)
        self.assertEqual(record, original_record)
        self.assertEqual(record_path.read_bytes(), original_record_bytes)

    def confirm_storyboard(self, request, *, dirty=()):
        for description in storyboard.plan(request, check_images=False)[3]:
            path = Path(description["path"])
            path.parent.mkdir(exist_ok=True)
            path.write_bytes((self.root / "board.png").read_bytes())
        version = self.runner.snapshot("job")["review"]["version"]
        self.write_json("inputs/review.json", {"confirmed_version": version, "dirty_segments": list(dirty)})

    def segment_restart_fixture(self, entrypoint):
        request, record = self.register_job(operation="segment")
        request.update(segment=1, segment_revision="draft")
        self.write_json("inputs/request.json", request)
        self.confirm_storyboard(request, dirty=[1] if entrypoint == "continue" else [])
        draft = self.write_json("inputs/segment-edit.json", {
            "number": 1, "revision": "draft", "previous": {}, "prompt": "Discarded clip", "error": "Failed draft",
        })
        self.write_json("inputs/segment-draft/state.json", {"segs": {}})
        state = self.write_json("state.json", {"frames": {}, "segs": {"1": {"task": "paid-sibling", "h3": "Walk."}}})
        env = {"RUNNINGHUB_API_KEY": "test"}
        if entrypoint == "continue":
            start = lambda: self.runner.continue_film("job", env)
        else:
            start = lambda: self.runner.resume("job", env, intent="retrieve_only")
        return start, record, draft, state

    def test_segment_draft_survives_until_pipeline_restart_is_durable(self):
        for entrypoint in ("resume", "continue"):
            with self.subTest(entrypoint=entrypoint), mock.patch("shutil.which", return_value="/bin/tool"), \
                 mock.patch.object(jobs, "preflight"):
                start, _, draft, _ = self.segment_restart_fixture(entrypoint)
                self.crash_after_restart_save(start)
                self.assertEqual(json.loads((self.out / "inputs" / "request.json").read_text())["operation"], "segment")
                self.assert_crashed_job_retrievable(draft, "segment")

    def test_segment_restart_unlinks_draft_after_request_and_rolls_back_on_failure(self):
        for entrypoint in ("resume", "continue"):
            with self.subTest(entrypoint=entrypoint), mock.patch("shutil.which", return_value="/bin/tool"), \
                 mock.patch.object(jobs, "preflight"):
                start, record, draft, state = self.segment_restart_fixture(entrypoint)
                self.assert_restart_unlink_rolls_back(start, record, draft, state)

                def check_launch(_record, request, _env):
                    self.assertFalse(draft.exists())
                    self.assertEqual(json.loads((self.out / "inputs" / "request.json").read_text()), request)

                with mock.patch.object(self.runner, "launch", side_effect=check_launch) as launch:
                    result = start()
                launch.assert_called_once()
                self.assertEqual(result["operation"], "pipeline")
                self.assertFalse(draft.exists())

    def test_public_rewrite_checks_pause_before_retrying_invalid_response(self):
        pause = threading.Event()

        def invalid_response(*args, **kwargs):
            self.assertEqual(kwargs["should_pause"], pause.is_set)
            pause.set()
            return {"choices": [{"message": {"content": "invalid prompt"}}]}

        with mock.patch.object(rewrite.config, "llm_key", return_value="test-api-key"), \
             mock.patch.object(rewrite.http, "request", side_effect=invalid_response) as request:
            with self.assertRaises(control.JobPaused):
                rewrite.rewrite("Walk.", 1, 6, "9:16", rewriter_override="llm", should_pause=pause.is_set)
        request.assert_called_once()

    def test_request_budget_counts_only_records_that_can_be_written(self):
        request = {"kind": "film", "film": self.script, "frames": "shot"}
        self.script["look"] = "A" * 135_000
        with mock.patch.object(control, "effective_state_json_max_bytes", return_value=25_000):
            with self.assertRaises(jobs.InputError):
                jobs._validate_request_json_size(request)
            jobs._validate_request_json_size({**request, "drain_only": True})
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 100_000):
                with self.assertRaises(jobs.InputError):
                    jobs._validate_request_json_size({**request, "drain_only": True})
        with mock.patch.object(control, "effective_state_json_max_bytes", return_value=1_300_000):
            jobs._validate_request_json_size({**request, "frames": "none"})

    def test_missing_paid_clip_remains_retrievable_with_unknown_sibling(self):
        self.register_job(frame_mode="none")
        self.write_json("state.json", {"frames": {}, "segs": {
            "0": {"task": "paid", "file": "clips/seg1.mp4", "cny": 2},
            "1": {"submission_unknown": True},
        }})
        snapshot = self.runner.snapshot("job")
        self.assertTrue(snapshot["segments"][0]["task_pending"])
        self.assertEqual(snapshot["recovery_action"], "retrieve_only")
        pending, bad = jobs.unsettled_tasks(self.out, "film")
        self.assertFalse(bad)
        self.assertIn("paid", [task["task_id"] for task in pending])
        with mock.patch.object(self.runner, "launch") as launch, \
             mock.patch("shutil.which", return_value="/bin/tool"):
            self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only")
        self.assertTrue(launch.call_args.args[1]["drain_only"])

    def test_paid_clip_blocks_http_mutations_even_with_an_unsubmitted_edit(self):
        request, _ = self.register_job(status="succeeded")
        frames_dir = self.out / "frames"
        frames_dir.mkdir()
        board = self.root / "board.png"
        for description in storyboard.plan(request, check_images=False)[3]:
            Path(description["path"]).write_bytes(board.read_bytes())
        version = self.runner.snapshot("job")["review"]["version"]
        self.write_json("inputs/review.json", {"confirmed_version": version})
        clip = self.out / "clips" / "seg1.mp4"
        clip.parent.mkdir()
        live = {"task": "paid", "file": str(clip), "cny": 2, "revision": "previous", "zh": "Walk.", "h3": "Walk."}
        self.write_json("state.json", {"frames": {}, "segs": {"0": live}})
        client = self.workbench_client()
        http_runner = client.application.extensions["jobs"]
        pending_path = self.out / "inputs" / "segment-edit.json"
        for artifact_type in ("missing", "empty", "symlink"):
            clip.unlink(missing_ok=True)
            if artifact_type == "empty":
                clip.touch()
            elif artifact_type == "symlink":
                try:
                    clip.symlink_to(board)
                except OSError:
                    continue
            for has_draft in (False, True):
                pending_path.unlink(missing_ok=True)
                if has_draft:
                    self.write_json("inputs/segment-edit.json", {"number": 1, "revision": "draft", "previous": live, "prompt": "Draft"})
                    self.write_json("inputs/segment-draft/state.json", {"frames": {}, "segs": {}})
                with self.subTest(artifact=artifact_type, draft=has_draft, view=True):
                    card = segments.view(request, [], editable=True)[0]
                    self.assertTrue(card["task_pending"])
                    self.assertFalse(card["can_regenerate"])
                    self.assertFalse(card["can_rewrite"])
                for route, payload, expect_code in (
                    ("segments/1/regenerate", {"version": None}, True),
                    ("segments/1/rewrite", {}, True),
                    ("segments/rewrite", {"scope": "all"}, True),
                    ("frames/s1-1", {"prompt": "Change frame"}, False),
                ):
                    with self.subTest(artifact=artifact_type, draft=has_draft, route=route), \
                         mock.patch.object(http_runner, "launch") as launch:
                        response = client.post(f"/api/jobs/job/{route}", json=payload, headers=WORKBENCH_HEADERS)
                        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
                        body = response.get_json()
                        if expect_code:
                            self.assertEqual(body.get("code"), "segment_locked", response.get_data(as_text=True))
                        else:
                            self.assertEqual(body.get("error"), message("segment_locked", "zh-CN", number=1), response.get_data(as_text=True))
                        launch.assert_not_called()
                with self.subTest(artifact=artifact_type, draft=has_draft, route="continue"), \
                     mock.patch.object(http_runner, "launch") as launch:
                    review = self.write_json("inputs/review.json", {"confirmed_version": version, "dirty_segments": [1]})
                    try:
                        self.assertFalse(http_runner.snapshot("job")["can_continue"])
                        response = client.post("/api/jobs/job/continue", headers=WORKBENCH_HEADERS,
                                               json={"approved": True, "review_version": version})
                        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
                        self.assertEqual(response.get_json()["error"], message("continue_operation", "zh-CN"))
                        launch.assert_not_called()
                    finally:
                        storyboard.write_json(review, {"confirmed_version": version})

    def test_resume_recovers_live_paid_clip_instead_of_unsubmitted_edit(self):
        clip = self.out / "clips" / "seg1.mp4"
        clip.parent.mkdir()
        board = self.root / "board.png"
        board_bytes = board.read_bytes()
        live = {"task": "paid", "file": str(clip), "cny": 2, "revision": "live", "zh": "Original", "h3": "Walk."}
        original_shots = self.script["shots"]

        def download(_url, target):
            candidate = target.with_suffix(".download")
            candidate.write_bytes(b"recovered clip")
            candidate.replace(target)

        for has_sibling in (False, True):
            self.script["shots"] = original_shots if has_sibling else original_shots[:1]
            for artifact in ("missing", "empty", "symlink"):
                with self.subTest(has_sibling=has_sibling, artifact=artifact):
                    clip.unlink(missing_ok=True)
                    if artifact == "empty":
                        clip.touch()
                    elif artifact == "symlink":
                        self.symlink_or_skip(clip, board)
                    request, _ = self.register_job(operation="segment", frame_mode="none")
                    request.update(segment=1, segment_revision="draft")
                    self.write_json("inputs/request.json", request)
                    self.confirm_storyboard(request)
                    draft = self.write_json("inputs/segment-edit.json", {
                        "number": 1, "revision": "draft", "previous": live, "prompt": "Discarded clip",
                    })
                    staged_state = "inputs/segment-draft/state.json"
                    self.write_json(staged_state, {"segs": {"0": {"task": "staged-paid"}}})
                    records = {"0": live, "1": {"h3": "Second clip."}} if has_sibling else {"0": live}
                    self.write_json("state.json", {"frames": {}, "segs": records})
                    locked_context = segments.read_context(request)
                    self.assertTrue(segments.pending_edit_locked(request, locked_context))
                    self.assertEqual(segments.attempt_record(request, locked_context, 1)[1]["task"], "staged-paid")
                    self.assertFalse(self.runner.snapshot("job")["can_resume_pipeline"])
                    self.write_json(staged_state, {"segs": {}})

                    snapshot = self.runner.snapshot("job")
                    with self.subTest(action="snapshot"):
                        self.assertTrue(snapshot["can_resume_pipeline"])
                        self.assertTrue(snapshot["can_resume_video"])
                        self.assertEqual(snapshot["recovery_action"], "resume_pipeline" if has_sibling else "retrieve_only")

                    def recover_live_clip(_record, launch_request, _env):
                        self.assertEqual(launch_request["operation"], "pipeline")
                        self.assertFalse(draft.exists())
                        job = film.Job(self.out)
                        self.assertEqual(job.state["segs"]["0"], live)
                        film.gen_segment(job, self.script, film.plan(self.script["shots"])[0], [])

                    with mock.patch("shutil.which", return_value="/bin/tool"), \
                         mock.patch.object(self.runner, "launch", side_effect=recover_live_clip), \
                         mock.patch.object(rh, "poll", return_value={"state": "done", "url": "clip", "cny": 2}) as poll, \
                         mock.patch.object(rh, "submit_with_retry") as submit, \
                         mock.patch.object(film.http, "download", side_effect=download), mock.patch.object(media, "last_frame"):
                        if artifact == "symlink":
                            with self.assertRaises(jobs.InputError):
                                self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test", "LLM_API_KEY": "test"})
                            poll.assert_not_called()
                            submit.assert_not_called()
                            self.assertTrue(draft.exists())
                            self.assertEqual(board.read_bytes(), board_bytes)
                            continue
                        result = self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test", "LLM_API_KEY": "test"})
                    poll.assert_called_once_with("paid")
                    submit.assert_not_called()
                    self.assertEqual(result["segments"][0]["source_prompt"], "Original")
                    self.assertIsNone(result["segments"][0]["error"])
                    self.assertEqual(clip.read_bytes(), b"recovered clip")
                    self.assertEqual(board.read_bytes(), board_bytes)

    def test_storyboard_retains_dirty_segments_whose_paid_tasks_prevent_reset(self):
        clips = self.out / "clips"
        clips.mkdir()
        first_clip = clips / "seg1.mp4"
        second_clip = clips / "seg2.mp4"
        paid = {"task": "paid-first", "file": str(first_clip), "cny": 2}
        for redo in ([1], [1, 2]):
            with self.subTest(redo=redo):
                request, _ = self.register_job()
                request.update(redo=redo, reset_applied=False)
                request_path = self.write_json("inputs/request.json", request)
                self.confirm_storyboard(request, dirty=redo)
                first_clip.unlink(missing_ok=True)
                second_clip.write_bytes(b"old segment two")
                self.write_json("state.json", {"frames": {}, "segs": {
                    "0": paid, "1": {"task": "paid-second", "file": str(second_clip), "cny": 2},
                }})
                with mock.patch.object(film, "run") as run:
                    storyboard.run(request)
                self.assertEqual(film.Job(self.out).state["segs"]["0"], paid)
                self.assertEqual(second_clip.exists(), 2 not in redo)
                self.assertEqual(storyboard.review_state(self.out)["dirty_segments"], [1])
                self.assertTrue(self.runner.snapshot("job")["pending_video"])
                self.assertTrue(run.call_args.kwargs["no_assemble"])

        # On retry the recovered clip still belongs to the old reviewed frame.
        first_clip.write_bytes(b"recovered old clip")
        with mock.patch.object(film, "run") as run:
            storyboard.run(json.loads(request_path.read_text()))
        self.assertEqual(storyboard.review_state(self.out)["dirty_segments"], [1])
        self.assertTrue(run.call_args.kwargs["no_assemble"])
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch") as launch:
            self.runner.continue_film("job", {})
        next_request = launch.call_args.args[1]
        self.assertEqual(next_request["redo"], [1])
        self.assertFalse(next_request["reset_applied"])

    def test_redo_preserves_paid_failed_local_artifact_for_planning_and_blockers(self):
        request, _ = self.register_job(frame_mode="first")
        request["redo"] = [1]
        clip = self.out / "clips" / "seg2.mp4"
        clip.parent.mkdir()
        paid = {"task": "paid", "file": str(clip), "cny": 2, "subtitles": {},
                "provider": "comfyui", "comfyui_url": "http://127.0.0.1:8188"}
        for artifact_type in ("missing", "empty", "symlink"):
            clip.unlink(missing_ok=True)
            if artifact_type == "empty":
                clip.touch()
            elif artifact_type == "symlink":
                try:
                    clip.symlink_to(self.root / "board.png")
                except OSError:
                    continue
            with self.subTest(artifact=artifact_type):
                self.write_json("state.json", {"frames": {}, "segs": {"1": paid}})
                job = film.Job(self.out)
                if artifact_type == "symlink":
                    with self.assertRaises(OSError):
                        film.unaffected_segment_blocker(job, "first", [1])
                    self.assertEqual(film.invalidate_segments(job, "first", [1]), [2])
                    self.assertEqual(job.state["segs"]["1"], paid)
                    continue
                self.assertIsNone(film.unaffected_segment_blocker(job, "first", [1]))
                job.state["segs"]["1"]["attempt_blocked"] = True
                self.assertEqual(film.unaffected_segment_blocker(job, "first", [1]), {"idx": 1})
                job.state["segs"]["1"].pop("attempt_blocked")
                film.invalidate_segments(job, "first", [1])
                self.assertEqual(job.state["segs"]["1"], paid)
                self.assertEqual(film.invalidated_segment_records(job.state["segs"], "first", [1], job_dir=self.out), {"1": paid})
                self.assertIn("comfyui", inputs.needed_video_providers(request, {"VIDEO_PROVIDER": "runninghub"}))

    def test_cli_redo_recovers_paid_later_segment_without_resubmitting_it(self):
        self.register_job(frame_mode="first")
        paid = {"task": "paid-seg2", "file": "clips/seg2.mp4", "cny": 2, "subtitles": {}, "provider": "runninghub"}
        self.write_json("state.json", {"frames": {}, "segs": {"1": paid}})

        def prepare_prompts(job, *_args, **_kwargs):
            for segment in film.plan(self.script["shots"]):
                job.put("segs", str(segment["idx"]), h3="Walk.")

        def download(_url, path):
            path.write_bytes(b"clip")
            return path

        with mock.patch.object(film, "_preflight_candidate", return_value=(None, False)), \
             mock.patch.object(film, "stage_frames", return_value=[]), \
             mock.patch.object(film, "picture_paths", return_value=[]), \
             mock.patch.object(film, "_picture_paths", return_value=[]), \
             mock.patch.object(film, "stage_prompts", side_effect=prepare_prompts), \
             mock.patch.object(film, "stage_check"), mock.patch.object(film, "report"), \
             mock.patch.object(film.media, "join") as join, mock.patch.object(film.media, "last_frame"), \
             mock.patch.object(rh, "upload", return_value="image"), mock.patch.object(rh, "graph"), \
             mock.patch.object(rh, "submit_with_retry", return_value="new-task") as submit, \
             mock.patch.object(rh, "poll", return_value={"state": "done", "url": "clip", "cny": 2}) as poll, \
             mock.patch.object(film.http, "download", side_effect=download), \
             mock.patch.dict(os.environ, {"VIDEO_PROVIDER": "runninghub"}):
            with self.assertRaises(control.JobPaused):
                film.run(self.out, self.out / "inputs" / "film.json", mode="first", redo=[1])
        submit.assert_not_called()
        join.assert_not_called()
        poll.assert_called_once_with("paid-seg2")
        self.assertEqual(film.Job(self.out).state["segs"]["1"]["task"], "paid-seg2")

    def test_incomplete_paid_staged_media_remains_retrievable_and_recovers(self):
        request, _ = self.register_job(frame_mode="none")
        request.update(operation="segment", segment=1, segment_revision="a" * 32)
        paid = {"task": "paid", "file": "clips/seg1.mp4", "cny": 2, "provider": "runninghub"}
        staged_dir = self.out / "inputs" / f"segment-{request['segment_revision']}"
        for clip_content, tail_content, linked in ((b"", None, False), (b"clip", None, False),
                                                   (b"clip", b"", False), (b"", None, True)):
            with self.subTest(clip=clip_content, tail=tail_content, linked=linked):
                path = self.staged_segment(paid)
                pending = {**json.loads(path.read_text()), "version": None, "generated": False}
                storyboard.write_json(path, pending)
                clip = staged_dir / "clips" / "seg1.mp4"
                tail = clip.with_name("seg1-last.jpg")
                clip.parent.mkdir(exist_ok=True)
                clip.unlink(missing_ok=True)
                tail.unlink(missing_ok=True)
                if linked:
                    reference = self.root / "reference.txt"
                    reference.write_bytes(b"original")
                    self.symlink_or_skip(clip, reference)
                    self.symlink_or_skip(tail, reference)
                else:
                    clip.write_bytes(clip_content)
                if tail_content is not None:
                    tail.write_bytes(tail_content)
                for name in ("seg1.mp4", "seg1-last.jpg"):
                    (self.out / "clips" / name).unlink(missing_ok=True)
                context = segments.read_context(request)
                self.assertTrue(segments.pending_edit_locked(request, context))
                self.assertTrue(segments.edit_retrievable(request, context))
                tasks, unreadable = jobs.unsettled_tasks(self.out, "film")
                self.assertFalse(unreadable)
                self.assertEqual([task["state"] for task in tasks], ["task_pending"])
                self.assertFalse(segments.staged_clip_ready(pending, paid, out_dir=self.out))

                with mock.patch.object(film, "gen_segment", wraps=film.gen_segment) as generate, \
                     mock.patch.object(rh, "submit_with_retry") as submit, \
                     mock.patch.object(rh, "poll", return_value={"state": "done", "url": "clip", "cny": 2}) as poll, \
                     mock.patch.object(film.http, "download", side_effect=lambda _, target: target.write_bytes(b"recovered clip")), \
                     mock.patch.object(film, "stage_check"), mock.patch.object(film.media, "duration", return_value=6), \
                     mock.patch.object(film.media, "last_frame", side_effect=lambda _, target: target.write_bytes(b"tail")):
                    segments._regenerate(request)
                submit.assert_not_called()
                if clip_content:
                    generate.assert_not_called()
                    poll.assert_not_called()
                else:
                    generate.assert_called_once()
                    poll.assert_called_once_with("paid")
                self.assertEqual((self.out / "clips" / clip.name).read_bytes(), clip_content or b"recovered clip")
                self.assertEqual((self.out / "clips" / tail.name).read_bytes(), b"tail")
                if linked:
                    self.assertEqual(reference.read_bytes(), b"original")

    def test_missing_staged_clip_requires_saved_provider_credentials_and_runtime(self):
        request, _ = self.register_job(frame_mode="none")
        request.update(operation="segment", segment=1, segment_revision="a" * 32, drain_only=True)
        comfy_url = "http://127.0.0.1:8188"
        for provider in ("runninghub", "comfyui"):
            with self.subTest(provider=provider):
                paid = {"task": "paid", "file": "clips/seg1.mp4", "cny": 2, "provider": provider}
                if provider == "comfyui":
                    paid["comfyui_url"] = comfy_url
                self.staged_segment(paid)
                self.assertEqual(inputs.needed_video_providers(request, {}), [provider])
                self.assertEqual(inputs.resumable_comfyui_state(request, {}), ([comfy_url] if provider == "comfyui" else [], False))
                with mock.patch("shutil.which", return_value="/bin/tool"):
                    if provider == "runninghub":
                        with self.assertRaises(jobs.InputError) as raised:
                            segments.preflight(request, {})
                        self.assertEqual(raised.exception.key, "keys")
                    else:
                        with mock.patch.object(inputs, "resumable_comfyui_state", wraps=inputs.resumable_comfyui_state) as saved_runtime:
                            segments.preflight(request, {})
                        saved_runtime.assert_called_once_with(request, {})
                        runtime = self.workbench_client().application.extensions["jobs"].before_video_launch
                        with mock.patch.object(colab_runtime, "probe_comfyui", return_value={"online": False}) as probe:
                            with self.assertRaises(jobs.InputError) as offline:
                                runtime(request, {})
                        self.assertEqual(offline.exception.key, "comfy_offline")
                        self.assertEqual(probe.call_args.args[0]["COMFYUI_URL"], comfy_url)

    def symlink_or_skip(self, path, destination, *, directory=False):
        try:
            path.symlink_to(destination, target_is_directory=directory)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")

    def test_segment_publication_rejects_linked_staged_prompt_and_live_artifact_dirs(self):
        request, _ = self.register_job(frame_mode="none")
        request.update(operation="segment", segment=1, segment_revision="a" * 32)
        path = self.staged_segment({"file": "clips/seg1.mp4", "cny": 2})
        storyboard.write_json(path, {**json.loads(path.read_text()), "version": None, "generated": True})
        staged = path.parent / f"segment-{request['segment_revision']}"
        (staged / "clips").mkdir()
        (staged / "clips" / "seg1.mp4").write_bytes(b"clip")
        (staged / "clips" / "seg1-last.jpg").write_bytes(b"tail")
        (staged / "prompts").mkdir()
        prompt = staged / "prompts" / "seg1.h3.txt"
        other_dir = self.root / "other"
        other_dir.mkdir()
        reference = other_dir / "reference.txt"
        reference.write_text("original", encoding="utf-8")
        self.symlink_or_skip(prompt, reference)
        with self.assertRaises(OSError), mock.patch.object(segments, "publish_file") as publish, \
             mock.patch.object(media, "duration", return_value=8):
            segments._regenerate(request)
        publish.assert_not_called()
        self.assertFalse((self.out / "prompts" / prompt.name).exists())
        prompt.unlink()
        prompt.write_text("staged prompt", encoding="utf-8")
        for folder in ("prompts", "clips"):
            with self.subTest(folder=folder):
                destination = self.out / folder
                if destination.is_dir():
                    destination.rmdir()
                self.symlink_or_skip(destination, other_dir, directory=True)
                with self.assertRaises(OSError), mock.patch.object(media, "duration", return_value=8):
                    segments._regenerate(request)
                self.assertEqual(list(other_dir.iterdir()), [reference])
                self.assertEqual(reference.read_text(encoding="utf-8"), "original")
                destination.unlink()

    def test_prompt_atomic_write_rejects_legacy_temporary_symlinks(self):
        prompts = self.out / "prompts"
        prompts.mkdir()
        reference = self.root / "reference.txt"
        reference.write_text("original", encoding="utf-8")
        for filename in ("seg1.zh.txt", "seg2.h3.txt"):
            with self.subTest(filename=filename):
                self.symlink_or_skip(prompts / f".{filename}.tmp", reference)
                with self.assertRaises(OSError):
                    segments._write_text_atomic(prompts / filename, "new prompt")
                self.assertEqual(reference.read_text(encoding="utf-8"), "original")
                self.assertFalse((prompts / filename).exists())

    def test_assembly_rejects_linked_report_or_final_video(self):
        request, _ = self.register_job(frame_mode="none")
        request["operation"] = "assemble"
        clips = self.out / "clips"
        clips.mkdir()
        for segment in film.plan(self.script["shots"]):
            (clips / f"seg{segment['idx'] + 1}.mp4").write_bytes(b"clip")
        version = segments.assembly_status(request)["version"]
        self.write_json("inputs/assembly-edit.json", {"version": version, "revision": "assembly", "generated": True})
        (self.out / "inputs" / "assembled-assembly.mp4").write_bytes(b"candidate")
        reference = self.root / "reference.txt"
        reference.write_text("original", encoding="utf-8")
        for filename in ("film.mp4", "report.md"):
            with self.subTest(filename=filename):
                destination = self.out / filename
                self.symlink_or_skip(destination, reference)
                with self.assertRaises(OSError), mock.patch.object(segments, "publish_file") as publish:
                    segments.assemble(request)
                publish.assert_not_called()
                self.assertFalse((self.out / "inputs" / "previous-film-assembly.mp4").exists())
                self.assertEqual(reference.read_text(encoding="utf-8"), "original")
                destination.unlink()

    def test_storyboard_rejects_linked_frame_before_backup(self):
        request, _ = self.register_job(operation="frame")
        frames_dir = self.out / "frames"
        frames_dir.mkdir()
        original = self.root / "board.png"
        original_bytes = original.read_bytes()
        frame_path = frames_dir / "s1-1.png"
        self.symlink_or_skip(frame_path, original)
        self.write_json("inputs/frame-edit.json", {
            "key": "s1-1", "revision": "draft", "downloaded": True, "previous": {}, "prompt": "New frame", "cny": 0,
        })
        (self.out / "inputs" / "frame-draft.png").write_bytes(b"new frame")
        with self.assertRaises(OSError):
            storyboard.regenerate(request)
        self.assertFalse((self.out / "inputs" / "previous-frame-draft.png").exists())
        self.assertEqual(original.read_bytes(), original_bytes)

    def test_media_publication_streams_and_fsyncs_before_replace(self):
        source = self.out / "inputs" / "candidate.mp4"
        target = self.out / "film.mp4"
        payload = b"video" * 300_000
        source.write_bytes(payload)
        target.write_bytes(b"previous")
        for force_fallback in (False, True):
            with self.subTest(force_fallback=force_fallback), \
                 mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=not force_fallback and control._supports_posix_dir_fd_ops()), \
                 mock.patch.object(Path, "read_bytes", side_effect=AssertionError("copy must stream")), \
                 mock.patch.object(control.os, "fsync", wraps=os.fsync) as flush:
                segments.publish_file(source, target)
                expected_syncs = 2 if control._supports_posix_dir_fd_ops() else 1
                self.assertEqual(flush.call_count, expected_syncs)
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(list(self.out.glob(".film.mp4.*.tmp")), [])

    def test_media_rejects_linked_render_paths_before_ffmpeg(self):
        source = self.out / "source.mp4"
        source.write_bytes(b"source clip")
        reference = self.root / "reference.txt"
        reference.write_bytes(b"original")
        assembly = self.out / "inputs" / "assembled-draft.mp4"
        final = self.out / "film.mp4"
        tail = self.out / "seg1-last.jpg"
        for operation, output, linked_path in (
            (media.join, final, self.out / ".film.mp4.tmp.mp4"),
            (media.join, assembly, assembly.with_name(".assembled-draft.mp4.tmp.mp4")),
            (media.join, final, final),
            (media.last_frame, tail, self.out / ".seg1-last.jpg.tmp.jpg"),
            (media.last_frame, tail, tail),
        ):
            for fallback in (False, True):
                with self.subTest(path=linked_path.name, fallback=fallback):
                    self.symlink_or_skip(linked_path, reference)
                    self.addCleanup(linked_path.unlink, missing_ok=True)
                    posix = control._supports_posix_dir_fd_ops() and not fallback
                    with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=posix), \
                         mock.patch.object(media.subprocess, "run", return_value=mock.Mock(stdout="64,64")), \
                         mock.patch.object(media, "has_audio", return_value=True), \
                         mock.patch.object(media, "ff", side_effect=AssertionError("unsafe paths must stop before FFmpeg")) as render:
                        with self.assertRaises(OSError):
                            operation([source] if operation is media.join else source, output)
                    render.assert_not_called()
                    self.assertTrue(linked_path.is_symlink())
                    self.assertEqual(reference.read_bytes(), b"original")
                linked_path.unlink(missing_ok=True)

    def test_retrieve_worker_replaces_empty_paid_clip_using_saved_task(self):
        self.register_job(frame_mode="none")
        clip = self.out / "clips" / "seg1.mp4"
        clip.parent.mkdir()
        clip.touch()
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", file=str(clip), cny=2, provider="runninghub")
        job.put("segs", "1", submission_unknown=True)
        planned = film.plan(self.script["shots"])
        references = {segment["idx"]: [] for segment in planned}

        def download(url, path):
            path.write_bytes(b"restored clip")

        with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "https://example.invalid/clip.mp4", "cny": 2}) as poll, \
             mock.patch.object(film.http, "download", side_effect=download), \
             mock.patch.object(film.media, "last_frame"):
            with self.assertRaises(control.JobPaused):
                film.stage_generate(job, self.script, planned, references, "none", drain_only=True)
        self.assertEqual(clip.read_bytes(), b"restored clip")
        poll.assert_called_once_with("paid")

    def test_completed_jobs_with_nonfinite_billing_cannot_be_deleted(self):
        _, record = self.register_job(status="succeeded", frame_mode="none")
        record.update(has_unsettled_tasks=False, state_unreadable=False)
        self.runner.save(record)
        (self.out / "clips").mkdir()
        (self.out / "clips" / "seg1.mp4").write_bytes(b"sample clip")
        self.write_json("state.json", {"frames": {}, "segs": {
            "0": {"task": "paid", "file": "clips/seg1.mp4", "cny": float("nan")},
        }})
        client = self.workbench_client()
        self.assertTrue(client.get("/api/jobs/job").get_json()["state_unreadable"])
        response = client.delete("/api/jobs/job", headers=WORKBENCH_HEADERS)
        self.assertEqual(response.status_code, 400, response.get_json())
        self.assertTrue(self.out.is_dir())

    def test_runninghub_invalid_metrics_are_finite_and_unknown(self):
        for invalid in ("NaN", "Infinity", "unknown", True, -1, []):
            with self.subTest(invalid=invalid), mock.patch.object(rh, "_post", return_value={
                "code": 0, "data": [{"fileUrl": "https://example.invalid/clip.mp4", "fileType": "mp4",
                                     "consumeMoney": invalid, "consumeCoins": invalid, "taskCostTime": invalid}],
            }):
                result = rh.poll("task", report_billing=True)
                self.assertEqual((result["cny"], result["run_seconds"]), (None, None))
                self.assertFalse(result["billing_known"])
                self.assertFalse(result["billing_complete"])
                json.dumps(result, allow_nan=False)

    def test_corrupt_log_counters_are_rebuilt_even_with_valid_offset(self):
        _, record = self.register_job(kind="one", status="running")
        self.runner.append_job_log("job", "[WARN] first warning\n")
        record.update(log_alert_counts={"warn": [], "error": True}, log_alert_seq=-1)
        self.runner.save(record)
        restarted = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restarted.close)
        restored = restarted.records["job"]
        self.assertEqual(restored["log_alert_counts"], {"warn": 1, "error": 0})
        self.assertEqual(restored["log_alert_seq"], 1)

    def test_deep_json_rejected_by_required_and_optional_routes(self):
        client = self.workbench_client()
        # Newer Python releases parse deeply nested arrays without a RecursionError.
        # Simulate the decoder failure to exercise the handler on every supported version.
        deep_json = b"[" * 2000 + b"]" * 2000
        real_loads = json.loads

        def load_request_body(value, **kwargs):
            if value == deep_json or value == deep_json.decode():
                raise RecursionError
            return real_loads(value, **kwargs)

        for route in ("/api/config", "/api/jobs/job/frames/s1-1/unlock", "/api/runtime/start"):
            with self.subTest(route=route):
                with mock.patch.object(json, "loads", side_effect=load_request_body):
                    response = client.post(route, headers=WORKBENCH_HEADERS, data=deep_json,
                                           content_type="application/json")
                self.assertEqual(response.status_code, 400, response.get_json())
                self.assertEqual(response.get_json()["code"], "request_json_invalid")
                self.assertEqual(response.get_json()["recovery"]["side_effects"], "none")

    def test_historical_bad_billing_keeps_valid_sibling_retrievable(self):
        self.register_job(frame_mode="none")
        (self.out / "clips").mkdir()
        (self.out / "clips" / "seg1.mp4").write_bytes(b"sample clip")
        self.write_json("state.json", {"frames": {}, "segs": {
            "0": {"task": "finished", "file": "clips/seg1.mp4", "cny": float("inf")},
            "1": {"task": "paid"},
        }})
        snapshot = self.runner.snapshot("job")
        self.assertTrue(snapshot["state_unreadable"])
        self.assertFalse(snapshot["segments"][0]["task_pending"])
        self.assertEqual(snapshot["recovery_action"], "retrieve_only")
        with mock.patch.object(self.runner, "launch") as launch, \
             mock.patch("shutil.which", return_value="/bin/tool"):
            self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only")
        self.assertTrue(launch.call_args.args[1]["drain_only"])

    def test_worker_bounds_unterminated_stdout_and_redacts_split_value(self):
        request, record = self.register_job(kind="one", status="queued")
        redact_value = "sample-credential"
        self.runner.remember_secrets({"APIMART_API_KEY": redact_value})
        stdout = io.StringIO("a" * (65536 - 5) + redact_value + "z" * 400_000 + "\n[WARN] after\n")
        child = mock.Mock(pid=3456, stdout=stdout)
        child.wait.return_value = jobs.EXIT_CODE_PAUSED
        with mock.patch.object(jobs.subprocess, "Popen", return_value=child), \
             mock.patch.object(jobs, "stop_child"), mock.patch.object(jobs, "stop_posix_descendants_on_exit"):
            self.runner.run(record, request, {})
        report = (self.runner.storage / "jobs" / "job.log").read_text()
        self.assertLess(len(report), 70_000)
        self.assertIn("[REDACTED]", report)
        self.assertNotIn(redact_value[:5], report)
        self.assertIn("[WARN] after", report)

    def test_fallback_control_write_removes_temp_on_keyboard_interrupt(self):
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), \
             mock.patch.object(control.config, "atomic_replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                control.write_control_file(self.out, {"action": "stop"})
        self.assertEqual(list((self.out / "inputs").glob(".control.*.tmp")), [])

    @unittest.skipUnless(os.name == "posix", "requires POSIX worker lock")
    def test_shutdown_never_report_stopped_with_unreleased_worker_lock(self):
        request, record = self.register_job(kind="one", status="queued")
        child = mock.Mock(pid=3456, stdout=io.StringIO())
        inherited_fds = []
        self.addCleanup(lambda: [os.close(fd) for fd in inherited_fds])

        def start_child(*args, **kwargs):
            inherited_fds.append(os.dup(kwargs["pass_fds"][0]))
            return child

        def finish_during_stop():
            record["status"] = "stopping"
            self.runner.close()
            return 0

        child.wait.side_effect = finish_during_stop
        with mock.patch.object(jobs.subprocess, "Popen", side_effect=start_child), \
             mock.patch.object(jobs, "stop_child"), mock.patch.object(jobs, "stop_posix_descendants_on_exit"):
            self.runner.run(record, request, {})
        self.assertEqual(jobs.probe_worker_lock(self.out), "held")
        self.assertNotEqual(record["status"], "stopped")
        self.assertEqual(record.get("pid"), 3456)

    def test_colab_collector_keeps_complete_output_when_tail_has_capacity(self):
        collector = colab_runtime._BoundedTextCollector()
        head = "a" * (1024 * 1024)
        tail = "b" * (512 * 1024)
        collector.append(head)
        collector.append(tail)
        self.assertEqual(collector.text(), head + tail)

    def test_colab_unicode_logs_are_bounded_on_enqueue(self):
        manager = colab_runtime.ColabRuntimeManager(self.root)
        self.addCleanup(manager.close)
        for index in range(20):
            manager._append_log("😀" * 40000 + f" line {index}")
        slot = manager._slot("primary")
        line_sizes = [len(line.encode()) for line in slot.logs]
        self.assertTrue(slot.logs_truncated)
        self.assertLessEqual(max(line_sizes), colab_runtime.MAX_READER_LINE_BYTES)
        self.assertLessEqual(sum(line_sizes), colab_runtime.STATUS_LOG_SLOT_MAX_BYTES * 2)
        self.assertTrue(slot.logs[-1].endswith("line 19"))

    def test_interrupted_demo_film_publication_preserves_previous_document(self):
        request, _ = self.register_job(demo=True)
        previous = self.write_json("inputs/demo-film.json", {"title": "previous"})
        with mock.patch.object(control, "_replace_at", side_effect=KeyboardInterrupt), \
             mock.patch.object(control.config, "atomic_replace", side_effect=KeyboardInterrupt), \
             mock.patch.object(film, "log_created_preflight", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                demo.run(request)
        self.assertEqual(json.loads(previous.read_text()), {"title": "previous"})

    def test_terminal_video_poll_clears_recovered_unknown_marker(self):
        job = film.Job(self.out)
        job.put("segs", "0", task="recovered", submission_unknown=True)
        (self.out / "clips").mkdir()
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "remote failed"}):
            with self.assertRaises(RuntimeError):
                film.gen_segment(job, self.script, film.plan(self.script["shots"])[0], [])
        self.assertTrue(job.state["segs"]["0"]["terminal_failed"])
        self.assertFalse(job.state["segs"]["0"]["submission_unknown"])

    def test_superseded_paid_edit_blocks_mutation_and_normal_deletion(self):
        request, _ = self.register_job(frame_mode="none")
        for staged, state in (({"task": "paid"}, "task_pending"),
                              ({"submission_unknown": True}, "submission_unknown"),
                              ({"cny": 2}, "generated"),
                              ({"file": "clips/seg1.mp4"}, "generated")):
            with self.subTest(staged=staged):
                path = self.staged_segment(staged, superseded=True)
                blocking, unreadable = jobs.unsettled_tasks(self.out, "film")
                self.assertFalse(unreadable)
                self.assertEqual([(item["kind"], item["state"]) for item in blocking], [("segment_edit", state)])
                with self.assertRaises(jobs.InputError):
                    self.runner.delete("job")
                for mutate in (
                    lambda: segments.regeneration_plan(request, 1, None),
                    lambda: segments.regeneration_plan(request, 2, None),
                    lambda: segments.prepare_rewrite_segment(request, 1),
                    lambda: segments.prepare_rewrite_prompts(request, "all"),
                    lambda: segments.rewrite_prompts(request),
                    lambda: segments.require_committed_publication(request),
                ):
                    with self.assertRaises(jobs.InputError) as raised:
                        mutate()
                    self.assertIn(raised.exception.key, ("segment_locked", "segment_publishing"))
                card = segments.view(request, [], editable=True)[0]
                self.assertFalse(card["can_regenerate"])
                self.assertTrue(card["publishing"] if state == "generated" else card[state])
                self.assertTrue(path.is_file())

    def test_partial_staged_clip_blocks_frame_edit(self):
        from PIL import Image

        self.register_job(status="succeeded")
        self.staged_segment({"cny": 2})
        (self.out / "frames").mkdir()
        Image.new("RGB", (64, 64)).save(self.out / "frames" / "s1-1.png")
        with mock.patch.object(self.runner, "launch") as launch:
            with self.assertRaises(jobs.InputError) as raised:
                self.runner.edit_frame("job", "s1-1", "new prompt", {"APIMART_API_KEY": "test"})
        self.assertEqual(raised.exception.key, "segment_locked")
        launch.assert_not_called()

    def test_recovered_frame_failure_clears_unknown_in_both_files(self):
        for moderation in (False, True):
            with self.subTest(moderation=moderation):
                request, _ = self.register_job(operation="frame")
                pending = dict(revision="a" * 32, key="s1-1", prompt="edited", task="recovered",
                               submission_unknown=True, submission_attempt="old")
                pending_file = self.write_json("inputs/frame-edit.json", pending)
                state_file = self.write_json("state.json", {"frames": {"s1-1": pending}})
                status = {"state": "failed", "error": "remote failed", "moderation_failed": moderation}
                with mock.patch.object(frames, "poll", return_value=status):
                    with self.assertRaises(RuntimeError):
                        storyboard.regenerate(request)
                for record in (json.loads(pending_file.read_text()),
                               json.loads(state_file.read_text())["frames"]["s1-1"]):
                    self.assertEqual(record["task"], "recovered")
                    self.assertTrue(record["task_failed"])
                    self.assertIs(record["submission_unknown"], False)
                    self.assertIsNone(record["submission_attempt"])

    def test_legacy_recovered_frame_failure_allows_sibling_retrieve(self):
        request, record = self.register_job(operation="frame")
        failed = dict(key="s1-1", prompt="edited", task="failed", task_failed=True, submission_unknown=True)
        self.write_json("inputs/frame-edit.json", failed)
        self.write_json("state.json", {"frames": {"s1-2": {"task": "paid"}}})
        result = {"storyboard": [{"key": "s1-1", "error": "failed"}, {"key": "s1-2", "task_pending": True}],
                  "can_resume_video": False}
        action, _ = self.runner._compute_recovery_action(record, result, request, segments.read_context(request), failed)
        self.assertEqual(action, "retrieve_only")
        with mock.patch.object(self.runner, "launch"):
            self.runner.resume("job", {"APIMART_API_KEY": "test"}, intent="retrieve_only")
        saved = json.loads((self.out / "inputs/request.json").read_text())
        self.assertEqual(saved["operation"], "frames")

    def test_downloaded_frame_ignores_pending_sibling_preflight_and_resume(self):
        request, _ = self.register_job(operation="frame")
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "revision": "a" * 32,
                                                  "downloaded": True, "prompt": "edited"})
        self.write_json("state.json", {"frames": {"s1-2": {"task": "paid"}}})
        inputs.preflight({**request, "drain_only": True}, {})
        with mock.patch.object(self.runner, "launch"):
            self.runner.resume("job", {}, intent="retrieve_only")
        self.assertEqual(json.loads((self.out / "inputs/request.json").read_text())["operation"], "frame")

    @unittest.skipUnless(os.name == "posix", "POSIX orphan worker")
    def test_first_stop_after_restart_uses_orphan_cleanup(self):
        _, record = self.register_job(kind="one", status="running")
        record.update(pid=12345, pid_identity="verified")
        self.runner.save(record)
        with mock.patch.object(jobs, "_posix_group_alive", return_value=True):
            restarted = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.records["job"]["status"], "interrupted")
        with mock.patch.object(jobs, "_posix_group_alive", return_value=True), \
             mock.patch.object(jobs, "process_alive", return_value=True), \
             mock.patch.object(jobs, "capture_process_identity", return_value="verified"), \
             mock.patch.object(jobs, "_terminate_verified_orphan") as terminate:
            before = restarted.snapshot("job", include_logs=False)
            status, stopped = restarted.stop("job", operation_id="operation")
        self.assertTrue(before["can_stop"])
        self.assertEqual((status, stopped["status"]), (200, "stopped"))
        terminate.assert_called_once_with(12345, "verified", str(self.out), expected_operation_id="operation")
        self.assertEqual(json.loads((self.out / "inputs/control.json").read_text())["action"], "stop")

    @unittest.skipUnless(os.name == "posix", "POSIX worker lock")
    def test_stop_without_operation_id_converges_pending_stop_after_lock_release(self):
        _, record = self.register_job(kind="one", status="interrupted")
        record.update(stop_requested=True)
        self.runner.save(record)
        client = self.workbench_client()
        with self.external_cli_lock():
            response = client.post("/api/jobs/job/stop", headers=WORKBENCH_HEADERS, json={})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.get_json()["status"], "interrupted")
            self.assertIs(response.get_json()["stop_requested"], True)
            self.assertNotIn("cleanup_failed", response.get_json())

        response = client.post("/api/jobs/job/stop", headers=WORKBENCH_HEADERS, json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "stopped")
        self.assertNotIn("stop_requested", response.get_json())

    def test_stop_returns_stopped_when_pending_worker_exits_during_snapshot(self):
        _, record = self.register_job(kind="one", status="interrupted")
        record.update(stop_requested=True, orphan_lock_unkeyed=True)
        self.runner.save(record)
        with mock.patch.object(self.runner, "_record_owns_live_process", side_effect=[(True, "job"), (False, None)]):
            status, snapshot = self.runner.stop("job", wait_seconds=0)
        self.assertEqual((status, snapshot["status"]), (200, "stopped"))
        self.assertNotIn("poll_url", snapshot)
        self.assertNotIn("stop_requested", snapshot)
        self.assertNotIn("orphan_lock_unkeyed", snapshot)

    @unittest.skipUnless(os.name == "posix", "POSIX worker lock")
    def test_interrupted_job_cannot_stop_external_cli(self):
        self.register_job(kind="one", status="interrupted")
        client = self.workbench_client()
        with self.external_cli_lock():
            response = client.post("/api/jobs/job/stop", headers=WORKBENCH_HEADERS, json={})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["code"], "job_not_active")
            snapshot = client.get("/api/jobs/job").get_json()
            self.assertIs(snapshot["can_stop"], False)
            self.assertEqual(snapshot["status"], "interrupted")
            self.assertNotIn("cleanup_failed", snapshot)

    @unittest.skipUnless(os.name == "posix", "POSIX orphan process group")
    def test_startup_defers_stopping_when_cli_holds_lock_for_leaderless_group(self):
        _, record = self.register_job(kind="one", status="stopping")
        pid = self.start_leaderless_group(hold_workbench_lock=False)
        record.update(pid=pid, pid_identity="previous-leader")
        self.runner.save(record)
        with self.external_cli_lock():
            restarted = jobs.Jobs(self.root, self.runner.storage)
            self.addCleanup(restarted.close)
            pending = restarted._run_states.get("job")
            if pending is not None:
                self.assertTrue(pending.event.wait(timeout=5))
            snapshot = restarted.snapshot("job", include_logs=False)
            self.assertEqual(snapshot["status"], "interrupted")
            self.assertIs(snapshot["stop_requested"], True)
            self.assertNotIn("cleanup_failed", snapshot)
            self.assertTrue(jobs._posix_group_alive(pid))

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process FD inspection")
    def test_startup_preserves_stop_request_when_recovery_thread_cannot_start(self):
        record_path = self.runner.storage / "jobs" / "job.json"
        for index, (previous_op, prev_unkeyed) in enumerate((
            ("operation", False), (None, False), ("", False), ("synthetic", True),
        )):
            with self.subTest(previous_op=previous_op, prev_unkeyed=prev_unkeyed):
                self.out = self.root / f"startup-{index}"
                _, record = self.register_job(kind="one", status="stopping")
                pid = self.start_leaderless_group(hold_workbench_lock=True)
                record.update(pid=pid, pid_identity="previous-leader", operation_id=previous_op)
                if prev_unkeyed:
                    record["orphan_lock_unkeyed"] = True
                self.runner.save(record)
                with mock.patch.object(jobs.Jobs, "_spawn_orphan_stop_recovery", side_effect=RuntimeError("thread unavailable")):
                    restarted = jobs.Jobs(self.root, self.runner.storage)
                self.addCleanup(restarted.close)
                snapshot = restarted.snapshot("job", include_logs=False)
                self.assertEqual(snapshot["status"], "interrupted")
                self.assertIs(snapshot.get("stop_requested"), True)
                self.assertIs(snapshot["can_stop"], True)
                self.assertNotIn("cleanup_failed", snapshot)
                persisted = json.loads(record_path.read_text())
                for restored in (snapshot, persisted):
                    if previous_op is None:
                        self.assertNotIn("operation_id", restored)
                    else:
                        self.assertEqual(restored["operation_id"], previous_op)
                    if prev_unkeyed:
                        self.assertIs(restored.get("orphan_lock_unkeyed"), True)
                    else:
                        self.assertNotIn("orphan_lock_unkeyed", restored)

                status, stopped = restarted.stop("job", wait_seconds=5)
                self.assertEqual((status, stopped["status"]), (200, "stopped"))
                self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")
                self.assertNotIn("stop_requested", stopped)
                self.assertNotIn("orphan_lock_unkeyed", stopped)

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process FD inspection")
    def test_restart_recovers_stop_for_unkeyed_workbench_group(self):
        record_path = self.runner.storage / "jobs" / "job.json"
        for index, previous_op in enumerate((None, "")):
            with self.subTest(previous_op=previous_op):
                self.out = self.root / f"restart-{index}"
                _, record = self.register_job(kind="one", status="interrupted")
                pid = self.start_leaderless_group(hold_workbench_lock=True)
                record.update(pid=pid, pid_identity="previous-leader", operation_id=previous_op)
                self.runner.save(record)
                with mock.patch.object(self.runner, "_spawn_orphan_stop_recovery"):
                    status, snapshot = self.runner.stop("job", wait_seconds=0)
                self.assertEqual((status, snapshot["status"]), (202, "stopping"))
                persisted = json.loads(record_path.read_text())
                self.assertEqual(persisted["status"], "stopping")
                self.assertIs(persisted.get("orphan_lock_unkeyed"), True)
                self.assertTrue(persisted["operation_id"])
                self.assertEqual(jobs.probe_worker_lock(self.out), "held")

                restarted = jobs.Jobs(self.root, self.runner.storage)
                self.addCleanup(restarted.close)
                pending = restarted._run_states.get("job")
                if pending is not None:
                    self.assertTrue(pending.event.wait(timeout=5))
                stopped = restarted.snapshot("job", include_logs=False)
                self.assertEqual(stopped["status"], "stopped")
                self.assertEqual(stopped["operation_id"], persisted["operation_id"])
                self.assertFalse(jobs._posix_group_alive(pid))
                self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")
                settled = json.loads(record_path.read_text())
                for clean in (stopped, settled):
                    self.assertNotIn("stop_requested", clean)
                    self.assertNotIn("orphan_lock_unkeyed", clean)

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process FD inspection")
    def test_stop_rollback_preserves_empty_operation_id_and_pending_stop(self):
        record_path = self.runner.storage / "jobs" / "job.json"
        for method, failure, expected_error in (
            ("save", OSError("disk unavailable"), jobs.ControlWriteError),
            ("_spawn_orphan_stop_recovery", RuntimeError("thread unavailable"), RuntimeError),
        ):
            for pending_stop in (None, True):
                with self.subTest(method=method, pending_stop=pending_stop):
                    self.out = self.root / f"rollback-{method}-{pending_stop}"
                    _, record = self.register_job(kind="one", status="interrupted")
                    pid = self.start_leaderless_group(hold_workbench_lock=True)
                    record.update(pid=pid, pid_identity="previous-leader", operation_id="")
                    if pending_stop:
                        record["stop_requested"] = True
                    self.runner.save(record)
                    with mock.patch.object(self.runner, method, side_effect=failure):
                        with self.assertRaisesRegex(expected_error, str(failure)):
                            self.runner.stop("job", wait_seconds=0)
                    snapshot = self.runner.snapshot("job", include_logs=False)
                    self.assertIs(snapshot["can_stop"], True)
                    persisted = json.loads(record_path.read_text())
                    for restored in (snapshot, persisted):
                        self.assertEqual(restored["status"], "interrupted")
                        self.assertEqual(restored["operation_id"], "")
                        self.assertIs(restored.get("stop_requested"), pending_stop)
                        self.assertNotIn("orphan_lock_unkeyed", restored)

                    status, stopped = self.runner.stop("job", wait_seconds=5)
                    self.assertEqual((status, stopped["status"]), (200, "stopped"))
                    self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")
                    self.assertNotIn("stop_requested", stopped)
                    self.assertNotIn("orphan_lock_unkeyed", stopped)

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process FD inspection")
    def test_startup_stops_legacy_workbench_group_without_operation_id(self):
        _, record = self.register_job(kind="one", status="stopping")
        pid = self.start_leaderless_group(hold_workbench_lock=True)
        record.update(pid=pid, pid_identity="previous-leader", operation_id=None)
        self.runner.save(record)
        with mock.patch.object(jobs, "_terminate_verified_orphan", wraps=jobs._terminate_verified_orphan) as terminate:
            restarted = jobs.Jobs(self.root, self.runner.storage)
            self.addCleanup(restarted.close)
            pending = restarted._run_states.get("job")
            if pending is not None:
                self.assertTrue(pending.event.wait(timeout=5))
            terminate.assert_called_once_with(pid, "previous-leader", str(self.out), expected_operation_id=None)
        snapshot = restarted.snapshot("job", include_logs=False)
        self.assertEqual(snapshot["status"], "stopped")
        self.assertNotIn("cleanup_failed", snapshot)
        self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")

    @unittest.skipUnless(CAN_INSPECT_PROCESS_GROUP, "requires process FD inspection")
    def test_stop_terminates_legacy_workbench_group_without_operation_id(self):
        _, record = self.register_job(kind="one", status="interrupted")
        pid = self.start_leaderless_group(hold_workbench_lock=True)
        record.update(pid=pid, operation_id=None)
        self.runner.save(record)
        self.assertTrue(self.runner.snapshot("job", include_logs=False)["can_stop"])
        with mock.patch.object(jobs, "_terminate_verified_orphan", wraps=jobs._terminate_verified_orphan) as terminate:
            status, snapshot = self.runner.stop("job", wait_seconds=5)
            terminate.assert_called_once_with(pid, None, str(self.out), expected_operation_id=None)
        self.assertEqual((status, snapshot["status"]), (200, "stopped"))
        self.assertNotIn("cleanup_failed", snapshot)
        self.assertEqual(jobs.probe_worker_lock(self.out), "unlocked")

    def test_json_recursion_error_fails_closed(self):
        self.register_job(kind="one", status="interrupted")
        client = self.workbench_client()
        path = self.write_json("inputs/control.json", {"operation_id": "operation", "action": "pause"})
        with self.subTest(reader="safe_read_json"), mock.patch.object(json, "loads", side_effect=RecursionError):
            self.assertEqual(control.safe_read_json(path), (None, True))
        with self.subTest(reader="should_pause"), \
             mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "operation"}), \
             mock.patch.object(json, "loads", side_effect=RecursionError):
            self.assertIs(control.should_pause(self.out), True)
        with self.subTest(reader="request"):
            with mock.patch.object(json, "loads", side_effect=RecursionError):
                response = client.post("/api/jobs/job/stop", headers=WORKBENCH_HEADERS,
                                       data="{}", content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["code"], "request_json_invalid")

    def test_mixed_drain_preflight_accepts_a_ready_supplier(self):
        request, _ = self.register_job()
        request["drain_only"] = True
        endpoint = "https://worker.example"
        self.write_json("state.json", {"frames": {"s1-1": {"task": "frame-paid"}}, "segs": {
            "0": {"provider": "runninghub", "task": "rh-paid"},
            "1": {"provider": "comfyui", "task": "comfy-paid", "comfyui_url": endpoint},
        }})
        with mock.patch("shutil.which", return_value="/test/ffmpeg"):
            for env in ({"COMFYUI_API_KEY": "test", "COMFYUI_URL": endpoint},
                        {"RUNNINGHUB_API_KEY": "test"}, {"APIMART_API_KEY": "test"}):
                with self.subTest(env=env):
                    inputs.preflight(request, env)
            with self.assertRaises(jobs.InputError) as raised:
                inputs.preflight(request, {})
        self.assertEqual(raised.exception.key, "keys")

    def test_mixed_worker_drains_comfy_when_frame_and_runninghub_keys_missing(self):
        request, _ = self.register_job()
        endpoint = "http://localhost:8188"
        path = self.write_json("state.json", {"frames": {"s1-1": {"task": "frame-paid"}}, "segs": {
            "0": {"provider": "runninghub", "task": "rh-paid"},
            "1": {"provider": "comfyui", "task": "comfy-paid", "comfyui_url": endpoint},
        }})
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(comfy, "poll", return_value={"state": "done", "url": "http://localhost/result", "cny": 1}), \
             mock.patch.object(comfy, "download", side_effect=lambda _, dest: dest.write_bytes(b"clip")), \
             mock.patch.object(film.media, "last_frame"):
            with self.assertRaises(control.JobPaused):
                film.run(self.out, self.out / "inputs/film.json", mode=request["frames"], drain_only=True)
        state = json.loads(path.read_text())
        self.assertEqual(state["frames"]["s1-1"]["task"], "frame-paid")
        self.assertIn("APIMART_API_KEY", state["frames"]["s1-1"]["error"])
        self.assertEqual(state["segs"]["0"]["task"], "rh-paid")
        self.assertIn("RUNNINGHUB_API_KEY", state["segs"]["0"]["error"])
        self.assertEqual(state["segs"]["1"]["cny"], 1)

    def test_mixed_worker_drains_runninghub_when_comfy_key_missing(self):
        self.register_job(frame_mode="none")
        path = self.write_json("state.json", {"frames": {}, "segs": {
            "0": {"provider": "runninghub", "task": "rh-paid"},
            "1": {"provider": "comfyui", "task": "comfy-paid", "comfyui_url": "https://worker.example"},
        }})
        outcome = {"state": "done", "url": "https://download.example/clip", "cny": 1}
        with mock.patch.dict(os.environ, {"RUNNINGHUB_API_KEY": "test"}, clear=True), \
             mock.patch.object(rh, "poll", return_value=outcome), \
             mock.patch.object(comfy, "poll", side_effect=RuntimeError("ComfyUI poll HTTP 401")) as comfy_poll, \
             mock.patch.object(film.http, "download", side_effect=lambda _, dest: dest.write_bytes(b"clip")), \
             mock.patch.object(film.media, "last_frame"):
            with self.assertRaises(control.JobPaused):
                film.run(self.out, self.out / "inputs/film.json", mode="none", drain_only=True)
        comfy_poll.assert_not_called()
        state = json.loads(path.read_text())
        self.assertEqual(state["segs"]["0"]["cny"], 1)
        self.assertEqual(state["segs"]["1"]["task"], "comfy-paid")
        self.assertIn("COMFYUI_API_KEY", state["segs"]["1"]["error"])

    @unittest.skipUnless(os.name == "posix", "POSIX lock metadata")
    def test_worker_lock_rejects_multiple_links_and_skips_metadata_writes(self):
        lock_path = self.out / "inputs/worker.lock"
        lock_path.write_bytes(b"existing metadata")
        with mock.patch.object(control.os, "fstat", return_value=mock.Mock(st_mode=os.stat(lock_path).st_mode, st_nlink=2)):
            with self.assertRaises(OSError):
                control.open_safe_posix_worker_lock(self.out, create=True)
            with lock_path.open("r+b") as lock:
                control.write_posix_worker_lock_meta(lock.fileno(), {"pid": 99})
                control.clear_posix_worker_lock_meta(lock.fileno())
        self.assertEqual(lock_path.read_bytes(), b"existing metadata")

    def test_report_redacts_credential_crossing_display_boundary(self):
        app = create_app(self.root / "app", self.root / ".env")
        api_jobs = app.extensions["jobs"]
        self.addCleanup(api_jobs.close)
        _, record = self.register_job(kind="one", status="succeeded")
        api_jobs.records["job"] = record
        redacted_needle = "sample-credential"
        api_jobs.remember_secrets({"APIMART_API_KEY": redacted_needle})
        (self.out / "report.md").write_text("A" * (2 * 1024 * 1024 - 12) + redacted_needle, encoding="utf-8")
        response = app.test_client().get("/api/jobs/job")
        self.assertEqual(response.status_code, 200)
        report = response.get_json()["report"]
        self.assertNotIn(redacted_needle[:12], report[-30:])
        self.assertIn("[REDACTED]", report[-30:])

    def test_thread_start_failure_can_retry_stop(self):
        _, record = self.register_job(kind="one", status="running")
        run_state = jobs.RunState("operation")
        child = mock.Mock()
        self.runner._run_states["job"] = run_state
        self.runner.children["job"] = child
        self.addCleanup(self.runner.children.clear)
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                self.runner.stop("job", wait_seconds=0)
        self.assertFalse(run_state.stop_started)
        self.assertEqual(record["status"], "running")
        with mock.patch.object(jobs, "stop_child") as stop_child:
            stop_child.side_effect = lambda _: run_state.event.set()
            self.runner.stop("job")
        stop_child.assert_called_once_with(child)

    @unittest.skipUnless(os.name == "posix", "POSIX orphan worker")
    def test_orphan_thread_start_failure_can_retry_stop(self):
        _, record = self.register_job(kind="one", status="interrupted")
        record.update(pid=12345, pid_identity="verified")
        self.runner.save(record)
        with mock.patch.object(jobs, "_posix_group_alive", return_value=True), \
             mock.patch.object(jobs, "process_alive", return_value=True), \
             mock.patch.object(jobs, "capture_process_identity", return_value="verified"):
            with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")):
                with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                    self.runner.stop("job", operation_id="operation", wait_seconds=0)
            self.assertEqual(record["status"], "interrupted")
            self.assertNotIn("job", self.runner._run_states)
            self.assertFalse((self.out / "inputs/control.json").exists())
            with mock.patch.object(jobs, "_terminate_verified_orphan") as terminate:
                status, stopped = self.runner.stop("job", operation_id="operation")
            self.assertEqual((status, stopped["status"]), (200, "stopped"))
            terminate.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "POSIX delete lock")
    def test_delete_rejects_unsafe_lock_error_and_rechecks_inside_directory_fd(self):
        for unsafe in (PermissionError("unsafe inputs directory"), PermissionError(errno.EACCES, "access")):
            with self.subTest(unsafe=unsafe):
                self.register_job(kind="one", status="succeeded", demo=True)
                with mock.patch.object(self.runner, "_record_owns_live_process", return_value=(False, None)), \
                     mock.patch.object(control, "open_safe_posix_worker_lock", side_effect=unsafe), \
                     mock.patch.object(control, "_open_safe_inputs_dir_fd", side_effect=PermissionError("unsafe directory")):
                    with self.assertRaises(jobs.JobControlStateError):
                        self.runner.delete("job", force=True, acknowledge_unsettled=True)

    @unittest.skipUnless(os.name == "posix", "POSIX directory traversal")
    def test_execute_only_ancestor_is_traversed_without_following_links(self):
        ancestor = self.root / "ancestor"
        output = ancestor / "out"
        (output / "inputs").mkdir(parents=True)
        open_directory = os.open
        search_flag = 1 << 29
        observed = []

        def open_with_execute_only(path, flags, *args, **kwargs):
            if path == "ancestor":
                if not flags & search_flag:
                    raise PermissionError(errno.EACCES, "execute-only directory")
                observed.append(flags)
            return open_directory(path, flags & ~search_flag, *args, **kwargs)

        with mock.patch.object(os, "O_SEARCH", 0, create=True), \
             mock.patch.object(os, "O_PATH", search_flag, create=True), \
             mock.patch.object(os, "open", side_effect=open_with_execute_only):
            os.close(control._open_safe_dir_fd(output))
            os.close(control._open_safe_inputs_dir_fd(output))
        self.assertEqual(len(observed), 2)
        self.assertTrue(all(flags & os.O_NOFOLLOW for flags in observed))
        def reject_link(path, flags, *args, **kwargs):
            if path == "ancestor":
                raise OSError(errno.ELOOP, "link")
            return open_directory(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=reject_link):
            with self.assertRaises(PermissionError) as raised:
                control._open_safe_dir_fd(output)
        self.assertEqual(raised.exception.__cause__.errno, errno.ELOOP)

    def test_log_replay_adds_alerts_after_persisted_byte_offset(self):
        _, record = self.register_job(kind="one", status="running")
        self.runner.append_job_log("job", "[WARN] old warning\nTraceback (most recent call last):\n")
        self.runner.save(record)
        path = self.runner.storage / "jobs/job.log"
        old_size = path.stat().st_size
        with path.open("ab") as stream:
            stream.write((b"  traceback frame\n" * 245000) + b"ValueError: test\n[WARN] latest warning\n")
        restarted = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restarted.close)
        restored = restarted.records["job"]
        self.assertEqual(restored["log_alert_counts"], {"warn": 2, "error": 1})
        self.assertEqual(restored["log_alert_seq"], 3)
        self.assertGreater(restored["log_alert_offset"], old_size)
        restarted._replay_log_alerts_from_disk("job", restored)
        self.assertEqual(restored["log_alert_seq"], 3)

    def test_log_requests_bound_progress_on_long_unterminated_line(self):
        self.register_job(kind="one", status="failed")
        self.runner.append_job_log("job", ("A" * (1024 * 1024)) + "private content")
        first = self.runner.read_log_chunk("job", limit=4096)
        self.assertTrue(first["truncated"])
        self.assertGreater(first["next_offset"], 0)
        self.assertLessEqual(first["next_offset"], 256 * 1024)
        second = self.runner.read_log_chunk("job", offset=first["next_offset"], limit=4096)
        self.assertGreater(second["next_offset"], first["next_offset"])
        self.assertIn("line truncated", second["chunk"])
        self.assertNotIn("AAAA", first["chunk"] + second["chunk"])

    def test_truncated_colab_session_list_is_unavailable_and_not_cached(self):
        manager = colab_runtime.ColabRuntimeManager(self.root)
        self.addCleanup(manager.close)
        proc = mock.Mock(stdout=io.StringIO("header\n" + ("session record\n" * 400)), stdin=None)
        proc.poll.return_value = proc.wait.return_value = 0
        with mock.patch.object(colab_runtime, "MAX_COLLECTED_BYTES", 48), \
             mock.patch.object(colab_runtime.subprocess, "Popen", return_value=proc):
            self.assertFalse(manager._query_sessions("colab", "adc")["ok"])
        self.assertIsNone(manager._sessions_cache)

    def test_succeeded_snapshot_disables_continue_when_dirty_segment_has_paid_task(self):
        self.register_job(status="succeeded", frame_mode="none")
        self.write_json("inputs/review.json", {"dirty_segments": [1]})
        self.write_json("state.json", {"segs": {"0": {"task": "paid"}}, "frames": {}})
        snapshot = self.runner.snapshot("job", include_logs=False)
        self.assertTrue(snapshot["review"]["ready"])
        self.assertTrue(snapshot["pending_video"])
        self.assertFalse(snapshot["can_continue"])

    @unittest.skipUnless(os.name == "posix", "POSIX capability registration")
    def test_rename_registration_does_not_claim_replace_dir_fd_support(self):
        supported = {os.open, os.lstat, os.unlink, os.rename, os.mkdir}
        with mock.patch.object(os, "supports_dir_fd", supported):
            isolated_control = {"__package__": "h3ref", "__name__": "h3ref._control_capability_check"}
            exec(compile(Path(control.__file__).read_text(), control.__file__, "exec"), isolated_control)
        self.assertFalse(isolated_control["_POSIX_DIR_FD_CAPABLE"])
        target = self.out / "state.json"
        target.write_text("old", encoding="utf-8")
        with mock.patch.object(os, "replace", side_effect=AssertionError("unregistered function")):
            isolated_control["atomic_write_text_safe"](target, "new")
        self.assertEqual(target.read_text(encoding="utf-8"), "new")

    def test_run3_resume_rearms_skipped_reset_for_settled_segment(self):
        clips = self.out / "clips"
        clips.mkdir()
        for status in ("paused", "failed"):
            with self.subTest(status=status):
                request, _ = self.register_job(frame_mode="none", status=status)
                self.confirm_storyboard(request, dirty=[1])
                request.update(redo=[1], reset_applied=True, reset_skipped_segments=[2])
                self.write_json("inputs/request.json", request)
                first = clips / "seg1.mp4"
                first.write_bytes(b"clip")
                second = clips / "seg2.mp4"
                second.unlink(missing_ok=True)
                if status == "paused":
                    second.write_bytes(b"old clip")
                self.write_json("state.json", {"frames": {}, "segs": {
                    "0": {"task": "first", "file": str(first), "cny": 1},
                    "1": {"task": "second", "terminal_failed": status == "failed",
                          "file": str(second), "cny": 1 if second.exists() else None},
                }})
                self.assertTrue(self.runner.snapshot("job")["can_resume_video"])
                with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch") as launch:
                    self.runner.resume("job", {})
                next_request = launch.call_args.args[1]
                self.assertEqual(next_request["redo"], [2])
                self.assertFalse(next_request["reset_applied"])
                self.assertNotIn("reset_skipped_segments", next_request)

    def test_run3_malformed_skipped_reset_is_unreadable(self):
        request, _ = self.register_job(frame_mode="none")
        self.confirm_storyboard(request, dirty=[1])
        for invalid in (None, "1", [True], [0], [999], ["1"]):
            with self.subTest(invalid=invalid):
                self.write_json("inputs/request.json", {
                    **request, "redo": [1], "reset_applied": True, "reset_skipped_segments": invalid,
                })
                self.assertTrue(self.runner.snapshot("job")["state_unreadable"])
                with self.assertRaises(OSError):
                    storyboard.review_state(self.out, strict=True)

    def test_run3_pipeline_cannot_downgrade_over_locked_segment_edit(self):
        self.register_job(frame_mode="none")
        self.staged_segment({"task": "paid-edit"})
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch") as launch:
            with self.assertRaises(jobs.InputError):
                self.runner.resume("job", {})
        launch.assert_not_called()

    def test_run3_unsubmitted_frame_edit_cannot_resume_over_locked_segment(self):
        self.register_job(operation="frame")
        self.staged_segment({"task": "paid-edit"})
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "revision": "draft", "prompt": "Walk."})
        self.assertFalse(self.runner.snapshot("job")["can_resume_video"])
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch") as launch:
            with self.assertRaises(jobs.InputError):
                self.runner.resume("job", {})
            launch.assert_not_called()
            self.write_json("inputs/frame-edit.json", {"key": "s1-1", "revision": "draft", "task": "paid-frame"})
            self.runner.resume("job", {}, intent="retrieve_only")
        self.assertTrue(launch.call_args.args[1]["drain_only"])

    def test_run3_comfy_drain_uses_ready_saved_endpoint_with_partial_config(self):
        request, _ = self.register_job(frame_mode="none")
        request["drain_only"] = True
        for sibling in ({}, {"comfyui_url": "https://remote.example"}):
            self.write_json("state.json", {"segs": {
                "0": {"provider": "comfyui", "task": "local", "comfyui_url": "http://127.0.0.1:8188"},
                "1": {"provider": "comfyui", "task": "other", **sibling},
            }})
            with mock.patch("shutil.which", return_value="/test/ffmpeg"):
                for url in ("", "ftp://invalid"):
                    with self.subTest(sibling=sibling, url=url):
                        inputs.preflight(request, {"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": url})
        self.write_json("state.json", {"segs": {
            "0": {"provider": "comfyui", "task": "remote", "comfyui_url": "https://remote.example"},
            "1": {"provider": "comfyui", "task": "other"},
        }})
        with mock.patch("shutil.which", return_value="/test/ffmpeg"):
            inputs.preflight(request, {"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": "http://127.0.0.1:8188"})

    def test_run3_lower_segment_limit_does_not_block_paid_retrieval(self):
        request, _ = self.register_job(frame_mode="none")
        self.confirm_storyboard(request)
        self.write_json("state.json", {"frames": {}, "segs": {"1": {"task": "paid", "h3": "Walk."}}})
        with mock.patch.dict(os.environ, {"H3_MAX_SEGMENTS": "1"}), \
             mock.patch("shutil.which", return_value="/test/ffmpeg"), \
             mock.patch.object(self.runner, "launch") as launch:
            self.runner.resume("job", {"RUNNINGHUB_API_KEY": "test"}, intent="retrieve_only")
            launched = launch.call_args.args[1]
            with mock.patch.object(film, "stage_generate") as generate, self.assertRaises(control.JobPaused):
                storyboard.run(launched)
            self.assertEqual(len(generate.call_args.args[2]), 2)
            with self.assertRaises(jobs.InputError):
                inputs.validate(request, self.root, normalized_times=True)

    def test_run3_downgrade_blocks_skipped_resets(self):
        from scripts.prepare_downgrade import prepare_downgrade

        request, _ = self.register_job(frame_mode="none")
        self.write_json("state.json", {"frames": {}, "segs": {}})
        for skipped in ([2], [False], ["2"], -1):
            with self.subTest(skipped=skipped):
                self.write_json("inputs/request.json", {**request, "reset_skipped_segments": skipped})
                count, _, blockers = prepare_downgrade(self.runner.storage)
                self.assertEqual(count, 0)
                self.assertIn("reset_skipped_segments", " ".join(blockers))
                self.assertEqual(json.loads((self.runner.storage / "jobs/job.json").read_text())["status"], "paused")

    def test_run3_downgrade_blocks_unverifiable_single_clip(self):
        from scripts.prepare_downgrade import prepare_downgrade

        for state in (None, "bad json", "{}", '{"task": "paid"}'):
            with self.subTest(state=state):
                _, record = self.register_job(kind="one")
                record["has_unsettled_tasks"] = True
                self.runner.save(record)
                if state is not None:
                    (self.out / "state.json").write_text(state, encoding="utf-8")
                count, _, blockers = prepare_downgrade(self.runner.storage)
                self.assertEqual(count, 0)
                self.assertIn("single-clip", " ".join(blockers))
                self.assertEqual(json.loads((self.runner.storage / "jobs/job.json").read_text())["status"], "paused")

    def test_run3_runninghub_unknown_billing_keeps_downloaded_segment_complete(self):
        self.register_job(frame_mode="none")
        first, *_ = film.plan(self.script["shots"])
        job = film.Job(self.out)
        job.put("segs", "0", task="paid")
        response = {"code": 0, "data": [{"fileUrl": "clip", "consumeMoney": "unknown", "consumeCoins": -2}]}

        def download(_url, path):
            path.write_bytes(b"clip")

        with mock.patch.object(rh, "_post", return_value=response) as poll, \
             mock.patch.object(film.http, "download", side_effect=download), \
             mock.patch.object(media, "last_frame"), \
             mock.patch.dict(os.environ, {"VIDEO_PROVIDER": "runninghub"}):
            film.stage_generate(job, self.script, [first], {0: []}, "none", drain_only=True)
            film.stage_generate(job, self.script, [first], {0: []}, "none", drain_only=True)
        poll.assert_called_once()
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertIsNone(saved["cny"])
        self.assertIs(saved["billing_complete"], False)
        snapshot = self.runner.snapshot("job")
        self.assertFalse(snapshot["has_unsettled_tasks"])
        self.assertFalse(snapshot["billing_complete"])

    def test_run3_rewrites_keep_segment_draft_before_request_commit(self):
        for operation in ("rewrite_segment", "rewrite_prompts"):
            with self.subTest(operation=operation):
                _, _, draft, _ = self.segment_restart_fixture("resume")
                self.write_json("state.json", {"frames": {}, "segs": {}})
                real_save = self.runner.save

                def save(candidate):
                    if candidate["status"] == "queued":
                        self.assertTrue(draft.exists())
                    return real_save(candidate)

                with mock.patch.object(self.runner, "save", side_effect=save), \
                     mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch") as launch:
                    if operation == "rewrite_segment":
                        card = self.runner.snapshot("job")["segments"][0]
                        self.runner.start_video_operation("job", operation, {}, number=1, prompt="New prompt",
                                                          prompt_format="source", prompt_version=card["prompt_version"])
                    else:
                        self.runner.start_video_operation("job", operation, {}, scope="all")
                self.assertFalse(draft.exists())
                self.assertEqual(launch.call_args.args[1]["operation"], operation)

    def test_run3_staged_regeneration_is_seeded_before_publication(self):
        request, _ = self.register_job(frame_mode="none")
        previous = self.write_json("inputs/segment-edit.json", {"number": 2, "revision": "previous"})
        self.write_json("inputs/segment-previous/state.json", {"segs": {}})
        preparation = {"revision": "fresh", "previous": {}}
        real_write = segments.write_json

        def write(path, value):
            if path == previous:
                self.assertTrue((self.out / "inputs/segment-fresh/state.json").is_file())
                self.assertEqual(json.loads(previous.read_text())["revision"], "previous")
                raise OSError("injected publication error")
            real_write(path, value)

        with mock.patch.object(segments, "regeneration_plan", return_value=preparation), \
             mock.patch.object(segments, "assembly_status", return_value={"pending": True}), \
             mock.patch.object(segments, "write_json", side_effect=write):
            with self.assertRaisesRegex(OSError, "publication error"):
                segments.prepare_regeneration(request, 1, None)
        self.assertEqual(json.loads(previous.read_text())["revision"], "previous")
        self.assertFalse((self.out / "inputs/segment-fresh").exists())

    def test_run3_frame_edit_rollback_removes_precommit_orphan(self):
        request, _ = self.register_job(operation="frames", status="succeeded")
        self.confirm_storyboard(request)
        self.write_json("state.json", {"frames": {}, "segs": {}})
        job_file = self.runner.storage / "jobs/job.json"
        draft = self.out / "inputs/frame-edit.json"
        real_write = jobs.write_json
        crash_snapshot = {}

        def write(path, value):
            if path.name == "request.json" and value["operation"] == "frame":
                crash_snapshot.update(queued=job_file.read_bytes(), draft=draft.read_bytes())
                raise OSError("power loss")
            real_write(path, value)

        key = storyboard.plan(request, check_images=False)[3][0]["key"]
        with mock.patch.object(jobs, "write_json", side_effect=write), mock.patch.object(jobs, "preflight"):
            with self.assertRaisesRegex(OSError, "power loss"):
                self.runner.edit_frame("job", key, "New frame", {})
        job_file.write_bytes(crash_snapshot["queued"])
        draft.write_bytes(crash_snapshot["draft"])
        restarted = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restarted.close)
        self.assertFalse(draft.exists())
        self.assertTrue(restarted.snapshot("job")["review"]["ready"])

    @unittest.skipUnless(os.name == "posix", "POSIX directory fsync")
    def test_run3_restart_syncs_request_directory_before_unlink(self):
        request, record = self.register_job(frame_mode="none")
        draft = self.write_json("inputs/segment-edit.json", {"applied": True})
        synced = set()
        real_sync = os.fsync
        real_unlink = control.safe_unlink_child

        def sync(fd):
            import stat

            if stat.S_ISDIR(os.fstat(fd).st_mode):
                synced.add("directory")
            else:
                synced.add("file")
            real_sync(fd)

        def unlink(parent, name, **kwargs):
            if name == draft.name:
                self.assertEqual(synced, {"file", "directory"})
                self.assertEqual(json.loads((parent / "request.json").read_text())["operation"], "frames")
            return real_unlink(parent, name, **kwargs)

        with mock.patch.object(os, "fsync", side_effect=sync), \
             mock.patch.object(control, "safe_unlink_child", side_effect=unlink), mock.patch.object(self.runner, "launch"):
            self.runner.restart(record, {**request, "operation": "frames"}, {}, unlink_inputs=(draft.name,))

    def test_run3_invalidate_preserves_clip_when_state_save_fails(self):
        job = film.Job(self.out)
        job.put("segs", "0", task="paid", cny=1, file="clips/seg1.mp4")
        clip = self.out / "clips/seg1.mp4"
        clip.parent.mkdir(exist_ok=True)
        clip.write_bytes(b"paid artifact")
        with mock.patch.object(job, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                film.invalidate_segments(job, "shot", [1])
        self.assertEqual(clip.read_bytes(), b"paid artifact")
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["task"], "paid")
        outside = self.root / "outside-clips"
        outside.mkdir()
        external_clip = outside / "seg1.mp4"
        external_clip.write_bytes(b"outside")
        linked_out = self.root / "linked-job"
        linked_out.mkdir()
        self.symlink_or_skip(linked_out / "clips", outside, directory=True)
        linked_job = film.Job(linked_out)
        linked_job.put("segs", "0", file="clips/seg1.mp4", cny=1)
        with self.assertRaises(OSError):
            film.invalidate_segments(linked_job, "shot", [1])
        self.assertEqual(external_clip.read_bytes(), b"outside")

    def test_run3_unlink_control_fallback_ignores_directory_and_sharing_lock(self):
        path = self.out / "inputs/control.json"
        path.mkdir()
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False):
            control.unlink_control_file(self.out)
            self.assertTrue(path.is_dir())
            path.rmdir()
            path.write_text("{}", encoding="utf-8")
            with mock.patch.object(Path, "unlink", side_effect=PermissionError("sharing lock")):
                control.unlink_control_file(self.out)
        self.assertTrue(path.is_file())

    def test_run3_linux_zombie_is_dead_for_stop_and_identity(self):
        from types import SimpleNamespace

        proc_stat = "345 (worker (example)) Z " + " ".join(["1"] * 25)
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix", "kill": mock.Mock()})
        with mock.patch.object(jobs, "sys", SimpleNamespace(platform="linux")), mock.patch.object(jobs, "os", fake_os), \
             mock.patch.object(Path, "is_file", return_value=True), mock.patch.object(Path, "read_text", return_value=proc_stat):
            self.assertFalse(jobs.process_alive(345))
            self.assertIsNone(jobs.capture_process_identity(345))

    @unittest.skipUnless(os.name == "posix", "POSIX renameat")
    def test_run3_join_publishes_staged_file_without_copy(self):
        source = self.out / "source.mp4"
        source.write_bytes(b"source")
        output = self.out / "film.mp4"
        created = []

        def encode(*args):
            staged = Path(args[-1])
            staged.write_bytes(b"joined")
            created.append(staged.stat().st_ino)

        with mock.patch.object(media.subprocess, "run", return_value=mock.Mock(stdout="480,270")), \
             mock.patch.object(media, "has_audio", return_value=True), mock.patch.object(media, "ff", side_effect=encode):
            media.join([source], output)
        self.assertEqual(output.stat().st_ino, created[0])
        self.assertEqual(output.read_bytes(), b"joined")

    def test_run3_demo_rejects_linked_plan_and_staging(self):
        victim = self.root / "victim"
        victim.write_text("original", encoding="utf-8")
        self.symlink_or_skip(self.out / "plan.json", victim)
        request, _ = self.register_job(kind="one", demo=True)
        with self.assertRaises(OSError), mock.patch("shutil.which", return_value=None):
            demo.run(request)
        self.assertEqual(victim.read_text(encoding="utf-8"), "original")
        stage = self.out / "inputs/.staging"
        stage.rmdir()
        self.symlink_or_skip(stage, self.root, directory=True)
        with self.assertRaises(OSError):
            demo.placeholder(self.out / "frame.png", "label", "9:16", staging_dir=stage)

    def test_run3_colab_discarded_long_line_keeps_alert_without_partial_value(self):
        phrase = "private-value-" + "v" * 10_000
        pad = "中" * (colab_runtime.MAX_READER_LINE_BYTES - 32)
        line = "ERROR: " + pad + phrase + "\n"
        manager = colab_runtime.ColabRuntimeManager(self.root / "runtime", redactor=lambda value: value.replace(phrase, "[REDACTED]"))
        process = mock.Mock(stdout=io.StringIO(line), stdin=None, returncode=0)
        process.poll.return_value = process.wait.return_value = 0
        manager._append_log("previous")
        with mock.patch.object(subprocess, "Popen", return_value=process):
            _, output = manager._run_command("colab", "oauth", ["exec"], environ={})
        slot = manager._slot("primary")
        self.assertFalse("private-value-" in output, "found an unredacted portion of the long value")
        self.assertEqual(slot.log_tracker.counts["error"], 1)
        self.assertTrue(slot.logs_truncated)
        self.assertIn("previous", slot.logs)
        self.assertLessEqual(len(slot.logs[-1].encode("utf-8")), colab_runtime.MAX_READER_LINE_BYTES)
        process.stdout = io.StringIO(line)
        with mock.patch.object(subprocess, "Popen", return_value=process):
            _, drive_output, _ = manager._run_drivemount_once("colab", "oauth", "demo", {})
        self.assertFalse("private-value-" in drive_output, "DriveMount returned an unredacted portion of the long value")
        self.assertEqual(slot.log_tracker.counts["error"], 2)

    def test_run3_subtitle_checks_skip_drain_and_honor_pause_before_vision(self):
        from h3ref import check

        request, _ = self.register_job(frame_mode="none")
        self.write_json("state.json", {"frames": {}, "segs": {"0": {"file": "seg1.mp4"}, "1": {"file": "seg2.mp4"}}})
        (self.out / "clips").mkdir()
        for number in (1, 2):
            (self.out / "clips" / f"seg{number}.mp4").write_bytes(b"clip")
        with mock.patch.object(film.config, "SUBTITLE_CHECKS_ENABLED", True), \
             mock.patch.object(film, "_all_segments_complete", return_value=True), \
             mock.patch.object(film, "stage_check") as stage_check, \
             mock.patch.object(media, "join"), mock.patch.object(film, "report"):
            film.run(self.out, self.out / "inputs/film.json", request["frames"], drain_only=True)
        stage_check.assert_not_called()
        pause = threading.Event()

        def sample(*args):
            pause.set()
            return []

        with mock.patch.object(media, "sample_frames", side_effect=sample), mock.patch.object(check.http, "request") as vision:
            with self.assertRaises(control.JobPaused):
                check.subtitles(self.out / "film.mp4", should_pause=pause.is_set)
        vision.assert_not_called()

    def test_run3_worker_rejects_invalid_boolean_environment(self):
        request, _ = self.register_job(frame_mode="none")
        path = self.out / "inputs/request.json"
        for name in ("H3_WORKBENCH_DEMO", "H3_DRAIN_ONLY", "H3_WORKBENCH_DRAIN_NO_ASSEMBLE"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                control.load_worker_request(path, env={name: "maybe"})
        self.assertEqual(control.load_worker_request(path, env={"H3_DRAIN_ONLY": "0"}), request)

    def test_run3_worker_frame_pause_is_sticky_and_drains_paid_video(self):
        request, _ = self.register_job(frame_mode="shot")
        planned = film.plan(self.script["shots"])
        pictures = {segment["idx"]: film.refs(self.script, segment, "shot") for segment in planned}
        job = film.Job(self.out)
        with mock.patch.object(frames, "draw", side_effect=control.JobPaused):
            with self.assertRaises(control.JobPaused):
                film.stage_frames(job, self.script, planned, pictures, optimize_storyboard=False, should_pause=lambda: False)
        job.put("segs", "1", task="paid")
        with mock.patch.object(film, "stage_frames", side_effect=control.JobPaused), \
             mock.patch.object(film, "stage_generate") as generate:
            with self.assertRaises(control.JobPaused):
                film.run(self.out, self.out / "inputs/film.json", request["frames"], should_pause=lambda: False)
        self.assertTrue(generate.call_args.kwargs["drain_only"])

    def test_run3_admission_is_rechecked_after_reference_and_prompt_preparation(self):
        pause = threading.Event()

        def shrink(_src, target):
            pause.set()
            target.write_bytes(b"demo")
            return target

        with mock.patch.object(media, "shrink", side_effect=shrink), \
             mock.patch.object(frames.http, "_open_fn", side_effect=AssertionError("upload crossed pause gate")) as provider, \
             mock.patch.object(frames.config, "apimart_key", return_value="test"):
            with self.assertRaises(control.JobPaused):
                frames.submit("Walk.", [self.root / "board.png"], "9:16", should_pause=pause.is_set)
        provider.assert_not_called()
        pause.clear()

        def make_prompt(*args, **kwargs):
            pause.set()
            return "prepared"

        with mock.patch.object(rewrite, "request", side_effect=make_prompt):
            infer = mock.Mock(return_value="")
            with self.assertRaises(control.JobPaused):
                rewrite.rewrite("Walk.", 0, 6, "9:16", infer=infer, should_pause=pause.is_set)
        infer.assert_not_called()

    def test_run3_colab_secondary_log_metadata_and_deque(self):
        from collections import deque

        manager = colab_runtime.ColabRuntimeManager(self.root / "runtime")
        manager._logs = []
        self.assertIsInstance(manager._logs, deque)
        manager._append_log("ERROR: secondary", slot="secondary")
        manager._slot("secondary").logs_truncated = True
        with mock.patch.object(colab_runtime, "probe_comfyui", return_value={"online": False, "configured": True, "nodes": []}), \
             mock.patch.object(colab_runtime, "find_colab_bin", return_value="/test/colab"), \
             mock.patch.object(manager, "_query_sessions", return_value={"named": {}, "orphans": []}):
            status = manager.status({"COMFYUI_URL": "http://127.0.0.1:8188"})
        self.assertEqual(status["logs"], ["ERROR: secondary"])
        self.assertTrue(status["logs_truncated"])
        self.assertEqual(status["log_alert_counts"]["error"], 1)

    def test_run3_bounded_redaction_uses_longest_match(self):
        report = self.out / "report.md"
        report.write_bytes(b"overlapping-value")
        self.assertEqual(control.safe_read_text_bounded(report, redactions=(b"overlap", b"overlapping-value")), "[REDACTED]")

    def test_run3_invalid_local_clip_does_not_hide_terminal_blocker_in_preflight(self):
        request, _ = self.register_job(frame_mode="none")
        (self.out / "clips").mkdir()
        (self.out / "clips/seg1.mp4").touch()
        self.write_json("state.json", {"segs": {"0": {"task": "paid", "terminal_failed": True, "cny": 1}}})
        with mock.patch("shutil.which", return_value="/fake/ffmpeg"):
            inputs.preflight(request, {"RUNNINGHUB_API_KEY": "test"})

    def test_run3_startup_skips_invalid_job_metadata(self):
        _, record = self.register_job(frame_mode="none")
        for index, fields in enumerate(({"output_dir": ""}, {"kind": "unknown"}, {"created_at": []})):
            self.runner.save({**record, "id": f"bad-{index}", **fields})
        restarted = jobs.Jobs(self.root, self.runner.storage)
        self.addCleanup(restarted.close)
        self.assertEqual(list(restarted.records), ["job"])

    def test_run3_correlation_log_rejects_symlink_and_strips_controls(self):
        client = self.workbench_client()
        storage = self.runner.storage
        external = self.root / "external-log"
        external.write_text("unchanged", encoding="utf-8")
        log = storage / "server.log"
        self.symlink_or_skip(log, external)
        with mock.patch.object(client.application.extensions["jobs"], "snapshot", side_effect=OSError("failed")):
            response = client.get("/api/jobs/missing", headers=WORKBENCH_HEADERS)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(external.read_text(encoding="utf-8"), "unchanged")
        log.unlink()

        from flask import request as flask_request

        error_handler = client.application.error_handler_spec[None][None][Exception]
        with client.application.test_request_context("/api/jobs/broken%0D%0Aforged"):
            flask_request.url_rule = None
            response = error_handler(OSError("failed"))
            self.assertEqual(response.status_code, 500)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.assertIn("brokenforged", log.read_text())

    def test_run3_storyboard_fallback_rejects_linked_film_source(self):
        source = self.out / "inputs/film.json"
        victim = self.root / "external-film.json"
        victim.write_text(json.dumps(self.script), encoding="utf-8")
        self.symlink_or_skip(source, victim)
        request = {"kind": "film", "operation": "pipeline", "demo": False, "output_dir": str(self.out),
                   "frames": "none", "lang": "en", "redo": [1]}
        with mock.patch.object(film, "run") as worker, self.assertRaises(jobs.InputError):
            storyboard.run(request)
        worker.assert_not_called()

    def test_run3_frame_failure_downgrade_preserves_latest_persisted_request(self):
        request, record = self.register_job(status="running")
        self.write_json("state.json", {"frames": {}, "segs": {}, "frame_failures": ["s1-1"]})
        path = self.write_json("inputs/request.json", {**request, "redo": [1], "reset_applied": True})
        self.assertEqual(self.runner._sync_completed_outputs_on_zero_exit(request, record, "en"), "succeeded")
        updated = json.loads(path.read_text())
        self.assertEqual(updated["operation"], "frames")
        self.assertTrue(updated["reset_applied"])
        self.assertEqual(updated["redo"], [1])

    def test_run3_managed_pause_retries_sharing_lock_then_latches(self):
        path = self.write_json("inputs/control.json", {"operation_id": "operation", "action": "pause"})
        real_open = control.open_safe_inputs_file
        failures_left = 4

        def open_control(*args, **kwargs):
            nonlocal failures_left
            if failures_left:
                failures_left -= 1
                raise PermissionError("sharing lock")
            return real_open(*args, **kwargs)

        with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "operation"}), \
             mock.patch.object(control, "open_safe_inputs_file", side_effect=open_control), \
             mock.patch.object(control.time, "sleep") as sleep:
            self.assertTrue(control.should_pause(self.out))
            self.assertEqual(sleep.call_count, 4)
            path.unlink()
            self.assertTrue(control.should_pause(self.out))
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_OPERATION_ID": "new-run"}):
                self.assertFalse(control.should_pause(self.out))

    def test_run3_single_clip_unknown_billing_survives_resume(self):
        import runpy
        from types import SimpleNamespace

        command = runpy.run_path(str(Path(__file__).resolve().parents[1] / "h3ref.py"))["cmd_one"]
        self.register_job(kind="one")
        self.write_json("state.json", {"task": "paid", "h3": "Walk."})
        response = {"code": 0, "data": [{"fileUrl": "clip", "consumeMoney": {}, "consumeCoins": "-1"}]}
        args = SimpleNamespace(out=str(self.out), image=[], check=False)

        def download(_url, path):
            path.write_bytes(b"saved clip")

        with mock.patch.object(rh, "_post", return_value=response) as poll, \
             mock.patch.object(film.http, "download", side_effect=download), \
             mock.patch.object(media, "duration", return_value=6):
            command(args)
            command(args)
        poll.assert_called_once()
        state = json.loads((self.out / "state.json").read_text())
        self.assertIsNone(state["cny"])
        self.assertIs(state["billing_complete"], False)
        self.assertFalse(self.runner.snapshot("job")["has_unsettled_tasks"])

    def test_run4p2_join_only_cleans_owned_staging_after_probe(self):
        clip = self.out / "clip.mp4"
        clip.touch()
        output = self.out / "film.mp4"
        entries = {}
        for suffix in ("backup", "h3join.stale", "h3join.foreign", "h3join.unknown", "h3join.directory", "h3join.bad-marker", "old-revision"):
            entry = self.out / (".assembled-previous.mp4.h3join.stale" if suffix == "old-revision" else f".film.mp4.{suffix}")
            entries[suffix] = entry
            entry.mkdir()
            (entry / "joined.mp4").touch()
            if suffix not in ("backup", "h3join.foreign"):
                (entry / ".h3ref-join-tmp").write_bytes(b"h3ref-media-join-v1\n" if suffix != "h3join.bad-marker" else b"wrong")
        (entries["h3join.unknown"] / "keep").touch()
        (entries["h3join.directory"] / "list.txt").mkdir()
        with mock.patch.object(media.subprocess, "run", side_effect=OSError("ffprobe failed")):
            with self.assertRaisesRegex(OSError, "ffprobe failed"):
                media.join([clip], output, cleanup_stale=True)
        self.assertTrue(all(entry.is_dir() for entry in entries.values()))
        with mock.patch.object(media.subprocess, "run", return_value=mock.Mock(stdout="0,32")):
            with self.assertRaises(ValueError):
                media.join([clip], output, cleanup_stale=True)
        self.assertTrue(all(entry.is_dir() for entry in entries.values()))


        def encode(*args):
            target = Path(args[-1])
            self.assertEqual((target.parent / ".h3ref-join-tmp").read_bytes(), b"h3ref-media-join-v1\n")
            target.write_bytes(b"joined")

        with mock.patch.object(media.subprocess, "run", return_value=mock.Mock(stdout="32,32")), \
             mock.patch.object(media, "has_audio", return_value=True), \
             mock.patch.object(media, "ff", side_effect=encode):
            media.join([clip], output, cleanup_stale=True)
            self.assertFalse(entries.pop("h3join.stale").exists())
            media.join([clip], self.out / "assembled-new.mp4", cleanup_stale=True, stale_prefix=".assembled-")
            self.assertFalse(entries.pop("old-revision").exists())
        self.assertTrue(all(entry.is_dir() for entry in entries.values()))

    def test_run4p2_cli_deferred_redo_preserves_clip_and_tail(self):
        self.register_job(frame_mode="first")
        first = {"task": "finished", "file": "clips/seg1.mp4", "cny": 1}
        self.write_json("state.json", {"segs": {"0": first, "1": {"task": "paid"}}})
        (self.out / "clips").mkdir()
        clip = self.out / "clips" / "seg1.mp4"
        tail = clip.with_name("seg1-last.jpg")
        clip.write_bytes(b"old clip")
        tail.write_bytes(b"old tail")
        with mock.patch.object(film, "stage_frames", return_value=[]), \
             mock.patch.object(film, "stage_generate") as recover, \
             mock.patch.object(film, "stage_prompts") as prompts, \
             mock.patch.object(media, "join") as join, self.assertRaises(control.JobPaused):
            film.run(self.out, self.out / "inputs" / "film.json", mode="first", redo=[1])
        self.assertTrue(recover.call_args.kwargs["drain_only"])
        prompts.assert_not_called()
        join.assert_not_called()
        self.assertTrue(clip.is_file())
        self.assertEqual(clip.read_bytes(), b"old clip")
        self.assertEqual(tail.read_bytes(), b"old tail")
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["task"], "finished")

    def test_run4p2_png_with_valid_crc_and_bad_pixels_is_not_published(self):
        import struct
        import zlib
        from PIL import Image

        def chunk(kind, payload):
            body = kind + payload
            return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))

        image = self.out / "damaged.png"
        header = struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)
        image.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                          + chunk(b"IDAT", b"invalid compressed pixels") + chunk(b"IEND", b""))
        with Image.open(image) as png:
            png.verify()
        self.assertFalse(film._published_frame(image))

    def test_run4p2_published_draw_accepts_local_image_with_unavailable_billing(self):
        from h3ref import config
        from PIL import Image
        image = self.out / "frame.png"
        Image.new("RGB", (8, 8)).save(image)
        original = image.read_bytes()
        for failure in (RuntimeError("poll unavailable"), config.MissingConfiguration("APIMart")):
            with self.subTest(failure=failure), \
                 mock.patch.object(frames, "poll", side_effect=failure, return_value={"state": "running"}), \
                 mock.patch.object(frames, "MAX_POLL_ATTEMPTS", 1), \
                 mock.patch.object(frames.time, "sleep"), mock.patch.object(frames.http, "download") as download:
                self.assertIsNone(frames.draw("draw", [], "9:16", image, task="saved", published=True))
                download.assert_not_called()
                self.assertEqual(image.read_bytes(), original)

    def test_run4p2_frame_redraw_keeps_known_charges_and_incomplete_history(self):
        from PIL import Image
        request, _ = self.register_job(operation="frame")
        revision = "a" * 32
        for previous, charge, total, complete in (
            ({"cny": 0.25}, None, 0.25, False),
            ({"cny": 0.25, "billing_complete": False}, 0.1, 0.35, False),
            ({"cny": 0.25}, 0.1, 0.35, True),
            ({}, 0.1, 0.1, True), ({"file": "previous.png"}, 0.1, 0.1, False),
            ({"cny": True}, 0.1, 0.1, False), ({}, None, None, False),
            ({"cny": 1e308}, 1e308, None, False),
        ):
            with self.subTest(previous=previous, charge=charge):
                (self.out / "frames/s1-1.png").unlink(missing_ok=True)
                self.write_json("state.json", {"frames": {"s1-1": previous}, "segs": {}})
                Image.new("RGB", (8, 8)).save(self.out / "inputs" / f"frame-{revision}.png")
                self.write_json("inputs/frame-edit.json", {"key": "s1-1", "revision": revision, "prompt": "new",
                                "previous": previous, "task": "accepted", "downloaded": True, "cny": charge})
                storyboard.regenerate(request)
                saved = film.Job(self.out).state["frames"]["s1-1"]
                self.assertEqual(saved["cny"], total)
                self.assertIs(saved["billing_complete"], complete)

    def test_run4p2_frame_redraw_recovers_revision_png_after_expired_poll(self):
        from PIL import Image
        request, _ = self.register_job(operation="frame")
        revision = "a" * 32
        temporary = self.out / "inputs" / f"frame-{revision}.png"
        Image.new("RGB", (8, 8)).save(temporary)
        original = temporary.read_bytes()
        self.write_json("state.json", {"frames": {"s1-1": {"cny": 0.25}}, "segs": {}})
        pending = self.write_json("inputs/frame-edit.json", {"key": "s1-1", "revision": revision, "prompt": "new",
                                  "previous": {"cny": 0.25}, "task": "accepted"})
        with mock.patch.object(frames, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(frames.http, "download") as download:
            storyboard.regenerate(request)
        download.assert_not_called()
        self.assertEqual((self.out / "frames" / "s1-1.png").read_bytes(), original)
        saved = json.loads(pending.read_text())
        self.assertTrue(saved["downloaded"])
        self.assertTrue(saved["applied"])
        self.assertFalse(saved["billing_complete"])

    def test_run4p2_storyboard_drains_deferred_redo_without_rewriting_or_assembly(self):
        request, _ = self.register_job(frame_mode="first")
        request.update(redo=[1], reset_applied=True, reset_skipped_segments=[2])
        with mock.patch.object(film, "run") as run:
            storyboard.run(request)
        for option in ("drain_only", "resume_frame_tasks", "no_assemble"):
            self.assertIs(run.call_args.kwargs.get(option), True)

    def test_run4p2_large_saved_request_retrieves_after_shot_limit_drops(self):
        request, _ = self.register_job(operation="frames")
        request["film"]["shots"] = [dict(self.script["shots"][0]) for _ in range(2001)]
        with mock.patch.dict(os.environ, {"H3_MAX_SHOTS": "1000"}):
            normalized = inputs.validate({**request, "drain_only": True}, self.root, normalized_times=True)
            self.assertEqual(len(normalized["film"]["shots"]), 2001)
            with self.assertRaises(inputs.InputError):
                inputs.validate(request, self.root, normalized_times=True)

    def test_run4p2_new_frame_edits_enforce_shot_limit_but_paid_edits_recover(self):
        from PIL import Image
        request, _ = self.register_job(operation="frame", status="succeeded")
        revision = "a" * 32
        pending = {"key": "s1-1", "revision": revision, "prompt": "new", "previous": {"error": "retry"}}
        self.write_json("state.json", {"frames": {"s1-1": {"error": "retry"}}})
        path = self.write_json("inputs/frame-edit.json", pending)
        with mock.patch.dict(os.environ, {"H3_MAX_SHOTS": "1"}), \
             mock.patch.object(frames, "draw", side_effect=AssertionError("admitted a new charge")):
            with self.assertRaises(inputs.InputError) as raised:
                self.runner.edit_frame("job", "s1-1", "new", {})
            self.assertEqual(raised.exception.key, "film_invalid")
            with self.assertRaises(inputs.InputError) as raised:
                storyboard.regenerate(request)
            self.assertEqual(raised.exception.key, "film_invalid")
        Image.new("RGB", (8, 8)).save(path.with_name(f"frame-{revision}.png"))
        self.write_json("inputs/frame-edit.json", {**pending, "task": "accepted"})
        with mock.patch.dict(os.environ, {"H3_MAX_SHOTS": "1"}), \
             mock.patch.object(frames, "poll", return_value={"state": "done", "cny": 0.1}):
            storyboard.regenerate(request)
        self.assertTrue(json.loads(path.read_text())["applied"])

    def test_run4p2_applied_segment_preflight_ignores_previous_clip_version(self):
        request, _ = self.register_job(operation="segment")
        pending = json.loads(self.staged_segment({}).read_text())
        request.update(segment=1, segment_revision=pending["revision"])
        self.write_json("inputs/segment-edit.json", {**pending, "applied": True, "version": None})
        (self.out / "clips").mkdir()
        (self.out / "clips/seg1.mp4").write_bytes(b"published")
        with mock.patch.object(segments.shutil, "which", return_value="ffmpeg"):
            segments.preflight(request, {})
            with self.assertRaises(inputs.InputError):
                segments.preflight({**request, "segment": 2}, {})

    def test_run4p2_segment_regenerate_refuses_live_lock_and_malformed_live_state(self):
        request, _ = self.register_job(operation="segment")
        pending = json.loads(self.staged_segment({"task": "staged"}).read_text())
        request.update(segment=1, segment_revision=pending["revision"])
        self.write_json("inputs/segment-edit.json", {**pending, "generated": True, "version": None})
        for live, code in (({"0": {"task": "live"}}, "segment_locked"),
                           ({"0": 7}, "segment_changed"), ([], "segment_changed")):
            with self.subTest(live=live):
                self.write_json("state.json", {"segs": live})
                with mock.patch.object(segments.shutil, "which", return_value="ffmpeg"):
                    with self.assertRaises(inputs.InputError) as raised:
                        segments.preflight(request, {})
                    self.assertEqual(raised.exception.key, code)
                with mock.patch.object(segments, "staged_clip_ready", side_effect=AssertionError("unsafe regeneration")):
                    with self.assertRaises(inputs.InputError) as raised:
                        segments._regenerate(request)
                    self.assertEqual(raised.exception.key, code)
                if live == {"0": 7}:
                    self.assertFalse(segments.edit_retrievable(request, segments.read_context(request)))

    def test_run4p2_clipless_rewrite_reconciles_live_billing(self):
        request, _ = self.register_job(frame_mode="none")
        for batch in (False, True):
            for staged in ({}, {"task": "failed", "terminal_failed": True, "error": "expired"}):
                with self.subTest(batch=batch, staged=staged):
                    live = {"revision": "previous", "file": "missing.mp4", "cny": None,
                            "billing_complete": False, "terminal_failed": True, "error": "old"}
                    self.write_json("state.json", {"segs": {"0": live}})
                    if batch:
                        revision = segments.prepare_rewrite_prompts(request, "all")
                    path = self.staged_segment(staged)
                    pending = json.loads(path.read_text())
                    self.write_json("inputs/segment-edit.json", {**pending, "previous": live})
                    self.write_json("state.json", {"segs": {"0": live}})
                    if batch:
                        with mock.patch.object(film.rewrite, "rewrite", return_value="Walk."):
                            segments.rewrite_prompts({**request, "segment_revision": revision})
                    else:
                        card = segments.view(request, [], True)[0]
                        segments.prepare_rewrite_segment(request, 1, prompt="Walk.", prompt_format="source",
                                                         prompt_version=card["prompt_version"])
                    record = film.Job(self.out).state["segs"]["0"]
                    self.assertIs(record["billing_complete"], False)
                    self.assertEqual(bool(record.get("terminal_failed")), bool(staged))
                    self.assertIsNone(record.get("file"))

    def test_run4p2_billing_totals_reject_negative_and_string_metrics(self):
        _, record = self.register_job()
        self.write_json("state.json", {"segs": {"0": {"cny": -5, "run_s": "2.5"},
                                              "1": {"cny": 7, "run_s": 4}}})
        snapshot = self.runner.snapshot("job", include_logs=False)
        self.assertEqual(snapshot["cost"]["video_cny"], 7)
        self.assertEqual(snapshot["cost"]["gpu_seconds"], 4)
        self.assertEqual(self.runner._compute_disk_summary(record)["cost_cny"], 7)
        self.assertIsNone(storyboard._finite_cost("1.5"))
        self.assertIsNone(segments._finite_metric(-1))
        self.assertEqual(jobs._safe_finite_float("1.5"), (0.0, True))

    def test_run4p2_unreadable_snapshots_clear_cached_billing(self):
        _, record = self.register_job(status="succeeded")
        record["billing_complete"] = True
        request_path = self.out / "inputs" / "request.json"
        request_text = request_path.read_text()
        for invalid in ("{", None):
            with self.subTest(invalid=invalid):
                if invalid is None:
                    request_path.unlink()
                else:
                    request_path.write_text(invalid)
                snapshot = self.runner.snapshot("job", include_logs=False)
                self.assertTrue(snapshot["state_unreadable"])
                self.assertFalse(snapshot["billing_complete"])
        request_path.write_text(request_text)
        with mock.patch.object(storyboard, "view", side_effect=ValueError("unreadable")):
            self.assertFalse(self.runner.snapshot("job", include_logs=False)["billing_complete"])
        with mock.patch.object(self.runner, "snapshot", side_effect=OSError("unreadable")):
            self.assertFalse(self.runner._safe_control_snapshot("job", record)["billing_complete"])

    def test_run4p2_unapplied_edit_billing_reaches_snapshot_and_summary(self):
        _, record = self.register_job(status="succeeded")
        for pending in ({"downloaded": True}, {"billing_complete": False, "cny": 0.2}, {"cny": "0.2"}):
            with self.subTest(pending=pending):
                self.write_json("inputs/frame-edit.json", {"key": "s1-1", **pending})
                self.assertFalse(self.runner.snapshot("job", include_logs=False)["billing_complete"])
                self.assertFalse(self.runner._compute_disk_summary(record)["billing_complete"])
        self.write_json("inputs/frame-edit.json", {"applied": True, "billing_complete": False})
        self.staged_segment({"file": "clip.mp4", "cny": 0.25, "billing_complete": False})
        self.assertFalse(self.runner.snapshot("job", include_logs=False)["billing_complete"])
        self.assertFalse(self.runner._compute_disk_summary(record)["billing_complete"])
        self.staged_segment({"file": "clip.mp4", "billing_complete": False}, superseded=True)
        self.assertFalse(self.runner._compute_disk_summary(record)["billing_complete"])

    def test_run4p2_legacy_one_clip_without_file_field_has_unknown_billing(self):
        _, record = self.register_job(kind="one", status="succeeded")
        (self.out / "clip.mp4").write_bytes(b"old clip")
        self.write_json("state.json", {"task": "accepted"})
        self.assertFalse(self.runner.snapshot("job", include_logs=False)["billing_complete"])
        self.assertFalse(self.runner._compute_disk_summary(record)["billing_complete"])

    def test_run5_resume_keeps_locked_frame_edit_during_operation_drift(self):
        self.write_json("state.json", {"frames": {"s1-2": {"task": "paid-sibling"}}})
        for edit in ({"task": "paid-edit"}, {"downloaded": True}, {"submission_unknown": True}):
            with self.subTest(edit=edit):
                self.register_job(operation="frames")
                pending = {"key": "s1-1", "prompt": "new", **edit}
                draft = self.write_json("inputs/frame-edit.json", pending)
                with mock.patch.object(self.runner, "launch") as launch, mock.patch("shutil.which", return_value="ffmpeg"):
                    with self.assertRaisesRegex(jobs.InputError, "^resume$"):
                        self.runner.resume("job", {"APIMART_API_KEY": "fixture"}, intent="retrieve_only")
                launch.assert_not_called()
                self.assertTrue(draft.is_file())
                self.assertEqual(json.loads(draft.read_text()), pending)

    def test_run4p2_downgrade_accepts_settled_archive_and_blocks_offline_billing(self):
        from scripts import prepare_downgrade as pd
        _, record = self.register_job(kind="one", status="succeeded")
        record.update(output_dir=str(self.root / "offline"), state_seeded=True,
                      has_unsettled_tasks=False, state_unreadable=False)
        for billing in ({}, {"billing_complete": True}):
            self.runner.save(record | billing)
            self.assertEqual(pd.prepare_downgrade(self.runner.storage, dry_run=True), (0, [], []))
        for kind in ("one", "film"):
            for billing in (False, "true", 1):
                with self.subTest(kind=kind, billing=billing):
                    self.runner.save(record | {"kind": kind, "state_seeded": False, "billing_complete": billing})
                    self.assertTrue(pd.prepare_downgrade(self.runner.storage, dry_run=True)[2])

        with mock.patch.dict(os.environ, {"H3_LANG": "zh-CN"}):
            blockers = pd.prepare_downgrade(self.runner.storage, dry_run=True)[2]
        self.assertIn("账单不完整", blockers[0])

    def test_run4p2_downgrade_checks_partial_and_invalid_costs_in_all_paid_records(self):
        from scripts import prepare_downgrade as pd
        for cost in ({"billing_complete": False, "cny": 0.25},
                     *({"cny": value} for value in (-1, True, "0.2", float("nan"), float("inf")))):
            with self.subTest(cost=cost, location="one"):
                self.write_json("state.json", cost)
                with self.assertRaises(ValueError):
                    pd._inspect_one(self.out, {})
            for section in ("frames", "segs"):
                with self.subTest(cost=cost, location=section):
                    self.write_json("state.json", {section: {"0": cost}})
                    with self.assertRaises(ValueError):
                        pd._inspect_film(self.out, {"status": "succeeded"})
            self.write_json("state.json", {})
            with self.subTest(cost=cost, location="frame-edit.json"):
                self.write_json("inputs/frame-edit.json", cost)
                with self.assertRaises(ValueError):
                    pd._inspect_film(self.out, {"status": "succeeded"})
            (self.out / "inputs" / "frame-edit.json").unlink()
            with self.subTest(cost=cost, location="staged"):
                revision = "b" * 32
                edit_path = self.write_json("inputs/segment-edit.json", {"number": 1, "revision": revision})
                self.write_json(f"inputs/segment-{revision}/state.json", {"segs": {"0": cost}})
                with self.assertRaises(ValueError):
                    pd._inspect_film(self.out, {"status": "succeeded"})
                edit_path.unlink()
        self.write_json("inputs/frame-edit.json", {"downloaded": True, "billing_complete": False, "cny": None})
        with self.assertRaises(ValueError):
            pd._inspect_film(self.out, {"status": "succeeded"})

    @unittest.skipIf(os.name == "nt", "POSIX worker locks")
    def test_run4p2_downgrade_rejects_inputs_identity_changes(self):
        from scripts import prepare_downgrade as pd
        _, record = self.register_job(kind="one", demo=True)
        first_out = self.root / "first"
        (first_out / "inputs").mkdir(parents=True)
        self.runner.save(record | {"id": "first", "output_dir": str(first_out)})
        acquire = pd._acquire_downgrade_lock
        inputs_dir = self.out / "inputs"
        for originally_present in (True, False):
            with self.subTest(originally_present=originally_present):
                if not originally_present:
                    inputs_dir.rename(self.root / "before-scan")
                with ExitStack() as worker:
                    def lock_and_change_inputs(out, **kwargs):
                        handle = acquire(out, **kwargs)
                        if out == (self.out if originally_present else first_out).resolve():
                            if originally_present:
                                inputs_dir.rename(self.root / "after-scan")
                            inputs_dir.mkdir()
                            worker.enter_context(jobs._acquire_posix_worker_lock(self.out))
                        return handle

                    with mock.patch.object(pd, "_acquire_downgrade_lock", side_effect=lock_and_change_inputs):
                        count, _, blockers = pd.prepare_downgrade(self.runner.storage)
                    self.assertEqual(count, 0)
                    self.assertTrue(blockers)
                    self.assertEqual(json.loads((self.runner.storage / "jobs" / "job.json").read_text())["status"], "paused")

    @unittest.skipIf(os.name == "nt", "POSIX descriptor limits")
    def test_run4p2_downgrade_converts_60_candidates_under_hard_fd_limit(self):
        from scripts import prepare_downgrade as pd
        for index in range(60):
            out = self.root / f"output-{index:02}"
            (out / "inputs").mkdir(parents=True)
            self.runner.save({"id": f"job-{index:02}", "kind": "one", "demo": True,
                              "status": "paused", "output_dir": str(out)})
        script = """
import json, resource, sys
from pathlib import Path
from scripts.prepare_downgrade import prepare_downgrade
resource.setrlimit(resource.RLIMIT_NOFILE, (48, int(sys.argv[2])))
print(json.dumps(prepare_downgrade(Path(sys.argv[1]))))
"""
        for hard_limit in (48, 128):
            with self.subTest(hard_limit=hard_limit):
                if hard_limit == 128:
                    for path in (self.runner.storage / "jobs").glob("*.json"):
                        self.runner.save({**json.loads(path.read_text()), "status": "paused"})
                result = subprocess.run([sys.executable, "-c", script, str(self.runner.storage), str(hard_limit)],
                                        capture_output=True, text=True, check=True, timeout=30)
                count, ids, blockers = json.loads(result.stdout)
                self.assertEqual((count, len(ids), blockers), (60, 60, []))

    @unittest.skipIf(os.name == "nt", "POSIX worker locks")
    def test_run5_downgrade_fd_fallback_rollback_respects_worker_and_changed_request(self):
        from scripts import prepare_downgrade as pd
        from contextlib import redirect_stderr
        _, first = self.register_job(operation="frames")
        first.update(has_unsettled_tasks=False, state_unreadable=False)
        original_request = {"_restore_operation": "frame", "operation": "frames", "drain_only": True}
        original = self.write_json("inputs/request.json", original_request)
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "task_failed": True, "previous": {}})
        other = self.root / "second"
        (other / "inputs").mkdir(parents=True)
        self.runner.save(first | {"id": "second", "output_dir": str(other), "demo": True})
        acquire, write = pd._acquire_downgrade_lock, pd.write_json
        for conflict in ("worker", "changed", "none"):
            with self.subTest(conflict=conflict), ExitStack() as competing_worker:
                original.write_text(json.dumps(original_request))
                self.runner.save(first)
                attempts = 0

                def acquire_after_exhaustion(out, **kwargs):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 2:
                        raise OSError(errno.EMFILE, "fixture descriptor exhaustion")
                    return acquire(out, **kwargs)

                def fail_later(path, doc):
                    if path.stem == "second":
                        if conflict == "worker":
                            competing_worker.enter_context(jobs._acquire_posix_worker_lock(self.out))
                        elif conflict == "changed":
                            original.write_text(json.dumps(json.loads(original.read_text()) | {"external": True}))
                        raise OSError("second write failed")
                    write(path, doc)

                report = io.StringIO()
                with mock.patch.object(pd, "_acquire_downgrade_lock", side_effect=acquire_after_exhaustion), \
                     mock.patch.object(pd, "write_json", side_effect=fail_later), redirect_stderr(report):
                    with self.assertRaisesRegex(OSError, "second write failed"):
                        pd.prepare_downgrade(self.runner.storage)
                if conflict == "none":
                    self.assertNotIn("rollback incomplete", report.getvalue())
                    expected_status, expected_operation = "paused", "frames"
                    self.assertEqual(json.loads(original.read_text()), original_request)
                else:
                    self.assertIn("rollback incomplete", report.getvalue())
                    expected_status, expected_operation = "interrupted", "frame"
                    request_on_disk = json.loads(original.read_text())
                    self.assertEqual(request_on_disk["operation"], expected_operation)
                    self.assertEqual(bool(request_on_disk.get("external")), conflict == "changed")
                saved = json.loads((self.runner.storage / "jobs/job.json").read_text())
                self.assertEqual((saved["status"], saved["operation"]), (expected_status, expected_operation))

    def test_run4p2_assembly_reclaims_marked_temp_from_previous_revision(self):
        request, _ = self.register_job(operation="assemble", frame_mode="none")
        clips = self.out / "clips"
        clips.mkdir()
        for number in (1, 2):
            (clips / f"seg{number}.mp4").write_bytes(b"clip")
        stale = self.out / "inputs" / ".assembled-prior.mp4.h3join.abandoned"
        stale.mkdir()
        (stale / ".h3ref-join-tmp").write_bytes(b"h3ref-media-join-v1\n")
        (stale / "joined.mp4").write_bytes(b"incomplete")
        segments.prepare_assembly(request, segments.assembly_status(request)["version"])
        with mock.patch.object(media.subprocess, "run", return_value=mock.Mock(stdout="32,32")), \
             mock.patch.object(media, "has_audio", return_value=True), \
             mock.patch.object(media, "duration", return_value=12), \
             mock.patch.object(media, "ff", side_effect=lambda *args: Path(args[-1]).write_bytes(b"joined")):
            segments.assemble(request)
        self.assertEqual((self.out / "film.mp4").read_bytes(), b"joined")
        self.assertFalse(stale.exists())

    def test_run4p2_join_fallback_preserves_unmarked_user_directory(self):
        output = self.out / "film.mp4"
        clip = self.out / "clip.mp4"
        clip.touch()
        backup = self.out / ".film.mp4.backup"
        backup.mkdir()
        (backup / "keep").touch()
        stale = self.out / ".film.mp4.h3join.stale"
        stale.mkdir()
        (stale / ".h3ref-join-tmp").write_bytes(b"h3ref-media-join-v1\n")
        with mock.patch.object(control, "_supports_posix_dir_fd_ops", return_value=False), \
             mock.patch.object(media.subprocess, "run", return_value=mock.Mock(stdout="32,32")), \
             mock.patch.object(media, "has_audio", return_value=True), \
             mock.patch.object(media, "ff", side_effect=lambda *args: Path(args[-1]).write_bytes(b"joined")):
            media.join([clip], output, cleanup_stale=True)
        self.assertTrue((backup / "keep").is_file())
        self.assertFalse(stale.exists())

    def test_run4p2_single_clip_report_formats_invalid_metrics_as_unknown(self):
        request, record = self.register_job(kind="one", status="succeeded")
        self.write_json("state.json", {"cny": "1.5", "run_s": -2})
        self.runner._sync_completed_outputs_on_zero_exit(request, record, "en")
        report = (self.out / "report.md").read_text()
        self.assertIn("Cost: —", report)
        self.assertIn("GPU seconds: —", report)

    def test_run4p2_snapshot_suppresses_batch_resume_for_downloaded_frame_edit(self):
        self.register_job(operation="frames")
        self.write_json("state.json", {"frames": {"s1-2": {"task": "paid-sibling"}}})
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "downloaded": True})
        snapshot = self.runner.snapshot("job", include_logs=False)
        self.assertFalse(snapshot["can_resume_frames"])

    def test_run5_downgrade_rejects_unbilled_failed_redraw(self):
        from scripts import prepare_downgrade as pd

        for billing in ({"billing_complete": False}, {"billing_complete": None}, {"file": "frame.png"}):
            with self.subTest(billing=billing), self.assertRaises(ValueError):
                pd._check_record_billing({"task_failed": True, **billing}, "frame")
        pd._check_record_billing({"task_failed": True}, "frame")

    def test_run5_downgrade_pins_restored_frame_operation(self):
        from scripts import prepare_downgrade as pd

        request, record = self.register_job(operation="frame")
        self.write_json("state.json", {"frames": {}, "segs": {}})
        self.write_json("inputs/frame-edit.json", {"applied": True})
        path = self.write_json("inputs/request.json", {
            **request, "operation": "frames", "drain_only": True, "_restore_operation": "frame",
        })
        self.assertEqual(pd.prepare_downgrade(self.runner.storage), (1, ["job"], []))
        self.assertEqual(json.loads(path.read_text())["operation"], record["operation"])
        for field, value in (("kind", "one"), ("demo", True), ("output_dir", str(self.root)), ("operation", "segment")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.write_json("inputs/request.json", request | {field: value})
                pd._inspect_film(self.out, record)

    @unittest.skipIf(os.name == "nt", "POSIX worker locks")
    def test_run5_downgrade_missing_lock_handle_fails_as_io_error(self):
        from scripts import prepare_downgrade as pd

        with mock.patch.object(pd, "_acquire_posix_worker_lock", return_value=None):
            with self.assertRaises(FileNotFoundError):
                pd._acquire_downgrade_lock(self.out, restore_request=True)

    def test_run5_downgrade_accepts_cloud_reparse_directory(self):
        from types import SimpleNamespace
        from scripts import prepare_downgrade as pd

        directory = self.out / "inputs"
        info = directory.stat()
        for tag, expected in ((0x9000001A, "dir"), (0xA0000003, "unreadable"), (0xA000000C, "unreadable")):
            cloud_stat = SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=info.st_ino,
                                         st_file_attributes=0x400, st_reparse_tag=tag)
            with self.subTest(tag=tag), mock.patch.object(pd, "_probe_output_dir_state", return_value="dir"), \
                 mock.patch.object(Path, "lstat", return_value=cloud_stat), \
                 mock.patch.object(pd.stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True):
                self.assertEqual(pd._inputs_signature(self.out)[0], expected)

    def test_run5_colab_session_identity_survives_redaction(self):
        session_name = "fixture"
        manager = colab_runtime.ColabRuntimeManager(self.root)
        manager._redactor = lambda text: text.replace(session_name, "[REDACTED]")
        self.addCleanup(manager.close)
        def sessions_process(*args, **kwargs):
            proc = mock.Mock(stdout=io.StringIO(f"[{session_name}] endpoint | Hardware: GPU\n"), stdin=None)
            proc.poll.return_value = proc.wait.return_value = 0
            return proc

        with mock.patch.object(colab_runtime.subprocess, "Popen", side_effect=sessions_process), \
             mock.patch.object(colab_runtime, "find_colab_bin", return_value="colab"), \
             mock.patch.object(colab_runtime, "probe_remote_queue_count", return_value=None), \
             mock.patch.object(manager, "_probe_slot", return_value={"online": False}), \
             mock.patch.object(manager, "status", return_value={}):
            sessions = manager._query_sessions("colab", "adc")
            self.assertTrue(sessions["ok"])
            self.assertEqual(len(sessions["named"]), 1)
            self.assertEqual(sessions["named"][0]["endpoint"], "endpoint")
            self.assertNotIn(session_name, repr(sessions))
            settings = dict(COLAB_SESSION=session_name)
            result = manager.stop(environ=settings, force=False)
        self.assertTrue(result["confirmation_required"])
        self.assertTrue(result["queue_unknown"])
        self.assertNotIn(session_name, repr(result))
        self.assertNotIn(session_name, repr(manager._sessions_cache))

    def test_run5_local_staged_tail_recovery_needs_no_provider(self):
        request, _ = self.register_job(frame_mode="none")
        revision = "a" * 32
        request.update(operation="segment", segment=1, segment_revision=revision, drain_only=True)
        self.staged_segment({"task": "paid", "file": "clips/seg1.mp4", "cny": 2})
        clip = self.out / "inputs" / f"segment-{revision}" / "clips" / "seg1.mp4"
        clip.parent.mkdir()
        clip.write_bytes(b"clip")
        with mock.patch("shutil.which", return_value="/bin/tool"):
            segments.preflight(request, {})
        self.assertEqual(inputs.needed_video_providers(request, {}), [])
        self.staged_segment({"task": "paid", "provider": "comfyui", "cny": 2,
                             "comfyui_url": "http://127.0.0.1:8188"})
        runtime = self.workbench_client().application.extensions["jobs"].before_video_launch
        with mock.patch.object(colab_runtime, "probe_comfyui") as probe:
            runtime(request, {})
        probe.assert_not_called()
        self.staged_segment({"task": "paid", "file": "clips/seg1.mp4"})
        with mock.patch("shutil.which", return_value="/bin/tool"), self.assertRaisesRegex(jobs.InputError, "^keys$"):
            segments.preflight(request, {})

    def test_run5_generated_marker_cannot_replace_staged_download_record(self):
        pending = {"generated": True}
        self.assertFalse(segments.staged_clip_ready(pending, {}))
        self.assertFalse(segments.staged_clip_ready(pending | {"publishing": True}, {"task": "paid"}))
        self.assertTrue(segments.staged_clip_ready(pending, {"cny": 0}))

    def test_run5_restart_keeps_new_operation_if_request_rollback_fails(self):
        request, record = self.register_job()
        staged = self.out / "inputs" / ("segment-" + "a" * 32)
        draft = self.write_json("inputs/segment-edit.json", {"number": 1, "revision": "a" * 32})
        staged.mkdir()
        unlink = control.safe_unlink_child
        replace = control.atomic_write_bytes_safe
        original_request = (self.out / "inputs/request.json").read_bytes()

        def fail_unlink(parent, name, **kwargs):
            if name == draft.name:
                raise OSError("publication failed")
            return unlink(parent, name, **kwargs)

        def fail_restore(path, content):
            if path.name == "request.json" and content == original_request:
                raise OSError("rollback failed")
            return replace(path, content)

        with mock.patch.object(control, "safe_unlink_child", side_effect=fail_unlink), \
             mock.patch.object(control, "atomic_write_bytes_safe", side_effect=fail_restore):
            with self.assertRaisesRegex(OSError, "publication failed"):
                with self.runner._rollback_companion_files(self.out, record, (), created_staged_revs=[staged.name[8:]]):
                    self.runner.restart(record, request | {"operation": "segment"}, {}, unlink_inputs=(draft.name,))
        self.assertEqual((record["operation"], record["status"]), ("segment", "failed"))
        self.assertEqual(json.loads((self.runner.storage / "jobs/job.json").read_text()), record)
        self.assertTrue(staged.is_dir())
        self.assertTrue(draft.is_file())

    def test_run5_billing_remains_incomplete_for_orphan_outputs_and_failed_edits(self):
        _, record = self.register_job()
        self.write_json("state.json", {"frames": {}, "segs": {}})
        for section, filename in (("frames", "s1-1.png"), ("clips", "seg1.mp4")):
            path = self.out / section / filename
            path.parent.mkdir()
            path.write_bytes(b"artifact")
            with self.subTest(section=section):
                self.assertFalse(self.runner.snapshot("job", include_logs=False)["billing_complete"])
                self.assertFalse(self.runner._compute_disk_summary(record)["billing_complete"])
            path.unlink()
        self.write_json("inputs/frame-edit.json", {"downloaded": True, "task_failed": True})
        self.assertFalse(jobs._pending_edits_billing_complete(self.out, {}))
        (self.out / "inputs/frame-edit.json").unlink()
        path = self.staged_segment({})
        path.write_text(json.dumps(json.loads(path.read_text()) | {"generated": True}))
        self.assertFalse(jobs._pending_edits_billing_complete(self.out, {"segs": {"0": {"revision": "previous"}}}))
        self.assertFalse(jobs._record_billing_complete({"cny": 1, "billing_complete": "false"}))
        self.assertFalse(jobs._record_billing_complete({"file": "frame.png", "task_failed": True}))

    def test_run5_downloaded_frame_edit_locks_drifted_frames(self):
        request, _ = self.register_job(operation="frames")
        self.write_json("state.json", {"frames": {}, "segs": {}})
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "downloaded": True})
        self.assertFalse(storyboard.can_edit_frames(request, "paused"))
        self.assertFalse(self.runner.snapshot("job", include_logs=False)["can_resume_video"])
        with mock.patch.object(storyboard, "plan", side_effect=AssertionError("worker started")):
            with self.assertRaises(jobs.InputError):
                storyboard.run(request)

    def test_run5_persisted_invalid_cost_marks_offline_state_unreadable(self):
        _, record = self.register_job(kind="one", status="succeeded")
        record.update(title="archived", progress_summary={}, has_unsettled_tasks=False, state_unreadable=False,
                      billing_complete=True, cost_cny="bad")
        self.assertIsNone(self.runner._persisted_summary_from_record(record))
        record["output_dir"] = str(self.root / "missing")
        summary = self.runner._compute_disk_summary(record)
        self.assertEqual(summary["cost_cny"], 0)
        self.assertTrue(summary["state_unreadable"])
        self.assertFalse(summary["billing_complete"])

    @unittest.skipIf(os.name == "nt", "POSIX file permissions")
    def test_run5_new_job_log_has_private_permissions(self):
        self.register_job()
        self.runner.append_job_log("job", "log entry\n")
        self.assertEqual((self.runner.storage / "jobs/job.log").stat().st_mode & 0o777, 0o600)

    def test_run5_windows_reparse_target_rejects_parent_traversal(self):
        from workbench.server import _parse_safe_windows_reparse_target

        self.assertIsNone(_parse_safe_windows_reparse_target("junction/../output", self.out))

    def test_run5_readonly_directory_fsync_is_supported(self):
        with mock.patch.object(control.os, "fsync", side_effect=OSError(errno.EROFS, "read-only")):
            control._fsync_dir_fd(123)

    def test_run5_colab_incomplete_alerts_and_deep_tracebacks_are_preserved(self):
        manager = colab_runtime.ColabRuntimeManager(self.root)
        manager._redactor = lambda text: text
        self.addCleanup(manager.close)
        for prefix in ("[ERR]", "[FATAL]", "[WARNING]", "WARN:", "TERMINAL_FAILED", "STAGING_PLAN_FAILED", "ValueError:"):
            with self.subTest(prefix=prefix):
                rendered = manager._reader_line(prefix + " incomplete credential", complete=False)
                self.assertTrue(rendered.startswith("ERROR:" if prefix == "ValueError:" else prefix))
                self.assertNotIn("credential", rendered)
        collector = colab_runtime._BoundedTextCollector(2048)
        collector.append("Traceback (most recent call last):\n")
        for _ in range(60):
            collector.append('  File "demo.py", line 2, in example\n')
        collector.append("ValueError: final exception\n")
        collector.append("padding\n" * 1000)
        self.assertIn("ValueError: final exception", collector.text())

    @unittest.skipIf(os.name == "nt", "POSIX worker locks")
    def test_run5_downgrade_sequential_revalidation_reports_partial_rollback(self):
        from scripts import prepare_downgrade as pd

        _, record = self.register_job(operation="frames")
        record.update(has_unsettled_tasks=False, state_unreadable=False)
        old_request = {"operation": "frames", "drain_only": True, "_restore_operation": "frame"}
        request_path = self.write_json("inputs/request.json", old_request)
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "previous": {}})
        second = self.root / "second"
        (second / "inputs").mkdir(parents=True)
        self.runner.save(record | {"id": "second", "output_dir": str(second)})
        job_path = self.runner.storage / "jobs/job.json"
        acquire, revalidate = pd._acquire_downgrade_lock, pd._revalidate_candidate
        for conflict, failure in ((False, "lock"), (True, "lock"), (False, "revalidate"), (True, "revalidate")):
            with self.subTest(conflict=conflict, failure=failure), ExitStack() as competing:
                self.runner.save(record)
                request_path.write_text(json.dumps(old_request))
                first_lock = True

                def first_written():
                    return json.loads(job_path.read_text())["status"] == "interrupted"

                def force_conflict():
                    if conflict:
                        competing.enter_context(jobs._acquire_posix_worker_lock(self.out))

                def exhaust_once(out, **kwargs):
                    nonlocal first_lock
                    if first_lock:
                        first_lock = False
                        raise OSError(errno.EMFILE, "descriptor budget")
                    if failure == "lock" and Path(out).resolve() == second.resolve() and first_written():
                        force_conflict()
                        raise OSError("changed candidate")
                    return acquire(out, **kwargs)

                def fail_second(candidate, signature):
                    if failure == "revalidate" and candidate[1]["id"] == "second" and first_written():
                        force_conflict()
                        raise ValueError("changed candidate")
                    revalidate(candidate, signature)

                with mock.patch.object(pd, "_acquire_downgrade_lock", side_effect=exhaust_once), \
                     mock.patch.object(pd, "_revalidate_candidate", side_effect=fail_second):
                    count, ids, blockers = pd.prepare_downgrade(self.runner.storage)
                self.assertEqual((count, ids, len(blockers)), (1, ["job"], 2) if conflict else (0, [], 1))
                self.assertIn("changed candidate", blockers[0])
                self.assertEqual(json.loads(job_path.read_text())["status"], "interrupted" if conflict else "paused")

    def test_run5_launch_failure_clears_restart_markers_and_restores_drain(self):
        request, record = self.register_job(operation="frame")
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "task": "accepted"})
        handle = mock.Mock()
        self.runner._pending_worker_locks["job"] = handle
        next_request = request | {"operation": "frames", "drain_only": True, "_restore_operation": "frame"}
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("could not start")):
            with self.assertRaisesRegex(RuntimeError, "could not start"):
                self.runner.restart(record, next_request, {})
        handle.close.assert_called_once()
        self.assertNotIn("job", self.runner._pending_worker_locks)
        saved = json.loads((self.runner.storage / "jobs/job.json").read_text())
        self.assertEqual((saved["operation"], saved["status"]), ("frame", "failed"))
        self.assertEqual(json.loads((self.out / "inputs/request.json").read_text())["operation"], "frame")
        self.assertIn("progress_summary", saved)
        self.assertFalse(any(field.startswith("restart_") for field in saved))

    def test_run5_rewrite_plan_precedes_clipless_record_reset(self):
        request, _ = self.register_job(frame_mode="none")
        self.staged_segment({})
        self.write_json("state.json", {"segs": {"0": {"revision": "previous", "terminal_failed": True, "error": "rejected"}}})
        card = segments.view(request, [], True)[0]
        rewrite_path = self.out / "inputs/prompt-rewrite.json"

        def fail_save(job, *, durable=False):
            self.assertTrue(durable)
            rewrite = json.loads(rewrite_path.read_text())
            self.assertFalse(rewrite["targets"][0]["previous"]["terminal_failed"])
            raise OSError("state write failed")

        with mock.patch.object(film.Job, "save", fail_save), self.assertRaisesRegex(OSError, "state write failed"):
            segments.prepare_rewrite_segment(request, 1, prompt="Revised", prompt_format="source",
                                             prompt_version=card["prompt_version"])
        self.assertFalse(rewrite_path.exists())
        self.assertTrue((self.out / "inputs/segment-edit.json").exists())
        self.assertTrue(film.Job(self.out).state["segs"]["0"]["terminal_failed"])

    def test_run5_segment_publication_requires_durable_staged_and_live_records(self):
        request, _ = self.register_job(frame_mode="none")
        revision = "a" * 32
        request.update(operation="segment", segment=1, segment_revision=revision, drain_only=True)
        self.staged_segment({"task": "paid", "file": "clips/seg1.mp4", "cny": 2})
        stage_dir = self.out / "inputs" / f"segment-{revision}"
        (stage_dir / "clips").mkdir()
        for name in ("seg1.mp4", "seg1-last.jpg"):
            (stage_dir / "clips" / name).write_bytes(b"media")
        durable_writes = []
        save, write = film.Job.save, segments.write_json

        def record_save(job, *, durable=False):
            save(job, durable=durable)
            if durable:
                durable_writes.append(job.dir.resolve())

        def verify_marker(path, payload):
            if path.name == "segment-edit.json" and payload.get("generated"):
                self.assertIn(stage_dir.resolve(), durable_writes)
                if payload.get("applied"):
                    self.assertIn(self.out.resolve(), durable_writes)
            return write(path, payload)

        with mock.patch.object(film.Job, "save", record_save), mock.patch.object(segments, "write_json", side_effect=verify_marker), \
             mock.patch.object(film.media, "duration", return_value=6):
            segments._regenerate(request)
        self.assertEqual(film.Job(self.out).state["segs"]["0"]["cny"], 2)

    def test_run5_frame_edit_clears_previous_segment_reset_fields(self):
        request, _ = self.register_job(operation="frames", status="succeeded")
        stale_fields = {"redo": [1], "reset_applied": True, "reset_skipped_segments": [1],
                        "segment": 1, "segment_revision": "old", "rewrite_scope": "all"}
        self.write_json("inputs/request.json", request | stale_fields)
        self.confirm_storyboard(request)
        self.write_json("state.json", {"frames": {}, "segs": {}})
        frame = storyboard.plan(request, check_images=False)[3][0]["key"]
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch"):
            self.runner.edit_frame("job", frame, "Revised frame", {})
        saved = json.loads((self.out / "inputs/request.json").read_text())
        self.assertEqual(saved["operation"], "frame")
        self.assertFalse(stale_fields.keys() & saved.keys())

    def test_run5_validation_skips_saved_frames_from_unsafe_output_path(self):
        request, _ = self.register_job()
        for output in ("sibling/../output", "output\x00"):
            with self.subTest(output=output), mock.patch.object(control, "safe_read_state_json") as read:
                inputs.validate(request | {"output_dir": output}, self.root, normalized_times=True)
            read.assert_not_called()

    def test_run5_single_clip_drain_pauses_for_missing_provider_config(self):
        import importlib.util
        from types import SimpleNamespace

        spec = importlib.util.spec_from_file_location("h3ref_run5_cli", Path(__file__).resolve().parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        args = SimpleNamespace(out=str(self.out), image=[])
        scenarios = (
            {"provider": "runninghub"},
            {"provider": "comfyui"},
            {"provider": "comfyui", "comfyui_url": "https://gpu.example"},
        )
        for state in scenarios:
            with self.subTest(state=state):
                self.write_json("state.json", {"task": "paid", "h3": "prompt", **state})
                with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=True), \
                     mock.patch.object(cli.config, "rh_key", side_effect=cli.config.MissingConfiguration("RunningHub")), \
                     mock.patch.object(cli.comfy, "poll", side_effect=AssertionError("must not poll ComfyUI without configuration")):
                    with self.assertRaises(control.JobPaused):
                        cli.cmd_one(args)

    def test_run5_running_frame_replaces_stale_published_media(self):
        from PIL import Image

        output = self.out / "frame.png"
        for image_format in ("JPEG", "WEBP"):
            Image.new("RGB", (8, 8)).save(output, format=image_format)
            with self.subTest(image_format=image_format):
                self.assertTrue(film._published_frame(output))
        def download_frame(_url, path):
            self.assertNotEqual(path, output)
            Image.new("RGB", (10, 10)).save(path)

        with mock.patch.object(frames, "poll", side_effect=[{"state": "running"}, {"state": "done", "url": "result", "cny": 1}]), \
             mock.patch.object(frames.time, "sleep"), mock.patch.object(frames.http, "download", side_effect=download_frame) as download:
            frames.draw("draw", [], "9:16", output, task="paid", published=True)
        download.assert_called_once()
        with Image.open(output) as replacement:
            self.assertEqual(replacement.size, (10, 10))
        with mock.patch.object(frames, "poll", return_value={"state": "failed", "moderation_failed": True, "error": "rejected"}):
            with self.assertRaises(frames.ContentPolicyError):
                frames.draw("draw", [], "9:16", output, task="paid", published=True)

    def test_run5_taskless_segment_drain_pauses_before_provider_lookup(self):
        job = film.Job(self.out)
        with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}), \
             mock.patch.object(film, "_video_provider_name", side_effect=AssertionError("provider lookup")):
            with self.assertRaises(control.JobPaused):
                film._generate_segment(job, self.script, {"idx": 0}, [])

    def test_run5_safe_output_child_normalizes_platform_root_alias(self):
        alias = self.root / "platform-alias"
        alias.mkdir()
        with mock.patch.object(control, "_normalize_platform_root_alias",
                               side_effect=lambda path: self.out if path == alias else path), \
             mock.patch.object(control, "is_reparse_or_symlink", side_effect=lambda path: path == alias):
            self.assertEqual(control.safe_output_child(alias, "state.json"), alias.resolve() / "state.json")

    def test_run5_dual_node_stop_returns_primary_log_snapshot(self):
        manager = colab_runtime.ColabRuntimeManager(self.root)
        self.addCleanup(manager.close)
        manager._append_log("[WARN] primary", slot="primary")
        other_status = {"logs": ["secondary only"], "logs_truncated": True, "log_alert_seq": 4,
                        "log_alert_counts": {"warn": 0, "error": 4},
                        "managed_nodes": [{"slot": "primary"}, {"slot": "secondary"}]}
        options = {"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": "http://127.0.0.1:8188,http://127.0.0.1:8199"}
        with mock.patch.object(colab_runtime, "find_colab_bin", return_value="colab"), \
             mock.patch.object(manager, "_run_cmd_for_slot", return_value=(0, "")), \
             mock.patch.object(manager, "status", return_value=other_status):
            status = manager.stop(environ=options, force=True)["status"]
        primary = status["managed_nodes"][0]
        for field in ("logs", "logs_truncated", "log_alert_seq", "log_alert_counts"):
            with self.subTest(field=field):
                self.assertEqual(status[field], primary[field])

    @unittest.skipIf(os.name == "nt", "POSIX worker locks")
    def test_run5_direct_cli_refuses_replaced_worker_lock(self):
        import fcntl

        lock = self.out / "inputs/worker.lock"
        flock = fcntl.flock

        def replace_after_flock(fd, operation):
            flock(fd, operation)
            if operation & fcntl.LOCK_EX:
                lock.rename(lock.with_suffix(".old"))
                lock.touch()

        with mock.patch.object(fcntl, "flock", side_effect=replace_after_flock):
            with self.assertRaises(OSError), film.hold_posix_worker_lock(self.out):
                self.fail("replacement lock was not held")

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_run5_close_does_not_signal_unverified_reaped_process_group(self):
        _, record = self.register_job(status="stopped")
        record.update(pid=12345, cleanup_failed=True)
        child = mock.Mock(pid=record["pid"])
        child.poll.return_value = 0
        self.runner._uncleaned_children["job"] = child
        with mock.patch.object(jobs, "_pid_identity_matches", return_value=False), \
             mock.patch.object(jobs, "_verify_posix_lock_group_ownership", return_value=False), \
             mock.patch.object(jobs, "stop_child") as stop:
            self.runner.close()
        stop.assert_not_called()

    def test_run5_artifact_uses_resolved_windows_output_root(self):
        from workbench import server

        self.register_job(kind="one", status="succeeded")
        artifact = self.out / "clip.mp4"
        artifact.write_bytes(b"clip")
        client = self.workbench_client()
        alias = self.root / "short-output"
        alias.mkdir()
        client.application.extensions["jobs"].records["job"]["output_dir"] = str(alias)
        resolve = Path.resolve

        def resolve_output(path, *args, **kwargs):
            return self.out.resolve() if path == alias else resolve(path, *args, **kwargs)

        with mock.patch.object(server, "os", mock.Mock(wraps=os, name="windows")) as mocked_os, \
             mock.patch.object(Path, "resolve", resolve_output), \
             mock.patch.object(segments, "visible_file", return_value=artifact.resolve()), \
             mock.patch.object(segments, "file_version", return_value=None):
            mocked_os.name = "nt"
            response = client.get("/api/jobs/job/files/clip.mp4")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"clip")
        response.close()

    def test_run5_restart_retains_companions_when_request_cannot_be_verified(self):
        request, record = self.register_job()
        revision = "a" * 32
        staged = self.out / "inputs" / f"segment-{revision}"
        staged.mkdir()
        draft = self.write_json("inputs/segment-edit.json", {"number": 1, "revision": revision})
        read, replace, unlink = control.safe_read_child_bytes, control.atomic_write_bytes_safe, control.safe_unlink_child
        rollback_attempted = False

        def fail_restore(path, content):
            if rollback_attempted and path.name == "request.json":
                raise OSError("request restore failed")
            return replace(path, content)

        def fail_verify(parent, name, **kwargs):
            if rollback_attempted and name == "request.json":
                raise OSError("request cannot be verified")
            return read(parent, name, **kwargs)

        def fail_unlink(parent, name, **kwargs):
            nonlocal rollback_attempted
            if name == draft.name:
                rollback_attempted = True
                raise OSError("publication failed")
            return unlink(parent, name, **kwargs)

        with mock.patch.object(control, "safe_read_child_bytes", side_effect=fail_verify), \
             mock.patch.object(control, "atomic_write_bytes_safe", side_effect=fail_restore), \
             mock.patch.object(control, "safe_unlink_child", side_effect=fail_unlink):
            with self.assertRaisesRegex(OSError, "publication failed"):
                with self.runner._rollback_companion_files(self.out, record, (), created_staged_revs=[revision]):
                    self.runner.restart(record, request | {"operation": "segment"}, {}, unlink_inputs=(draft.name,))
        saved = json.loads((self.runner.storage / "jobs/job.json").read_text())
        self.assertEqual((saved["operation"], saved["status"]), ("segment", "failed"))
        self.assertEqual(saved["error_code"], "rollback_failed")
        self.assertEqual(saved["operation_id"], record["operation_id"])
        self.assertTrue(draft.is_file())
        self.assertTrue(staged.is_dir())

    def test_run5_resume_clears_reset_fields_when_switching_to_frames(self):
        request, _ = self.register_job(operation="assemble")
        self.write_json("state.json", {"frames": {"s1-1": {"task": "paid"}}, "segs": {}})
        reset = {"redo": [1], "reset_applied": True, "reset_skipped_segments": [1]}
        self.write_json("inputs/request.json", request | reset)
        with mock.patch.object(jobs, "preflight"), mock.patch.object(self.runner, "launch"):
            self.runner.resume("job", {}, intent="retrieve_only")
        saved = json.loads((self.out / "inputs/request.json").read_text())
        self.assertEqual(saved["operation"], "frames")
        self.assertFalse(reset.keys() & saved.keys())
