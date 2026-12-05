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
from contextlib import contextmanager
from unittest import mock

from h3ref import colab_runtime, comfy, control, film, frames, rh
try:
    from tests.test_job_pause_stop import _sample_film
except ImportError:
    from test_job_pause_stop import _sample_film
from workbench import inputs, jobs, segments, storyboard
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
            request.update(prompt="Walk.", seconds=6, aspect="9:16")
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

    def start_leaderless_group(self, *, hold_workbench_lock):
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
        "source": "workbench", "operation_id": "operation", "pid": pid, "pgid": pid,
    })
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                 pass_fds=(fd,) if with_lock else ())
"""
        leader = subprocess.Popen(
            [sys.executable, "-c", script, str(self.out), str(hold_workbench_lock)],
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

    def test_recovered_terminal_segment_releases_pending_edit_lock(self):
        request, _ = self.register_job(frame_mode="none")
        self.staged_segment({"submission_unknown": True, "task": "recovered", "terminal_failed": True, "cny": 0})
        self.assertFalse(segments.pending_edit_locked(request, segments.read_context(request)))
        segments.require_committed_publication(request)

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
        self.write_json("inputs/frame-edit.json", {"key": "s1-1", "downloaded": True, "prompt": "edited"})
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
            self.assertIs(control.should_pause(self.out), False)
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
