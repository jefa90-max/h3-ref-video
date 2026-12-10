"""A failed storyboard item stays visible while all other images are attempted."""
import io
import json
import os
from struct import pack
import tempfile
import unittest
import urllib.error
from zlib import crc32
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from h3ref import control, film, frames
from workbench import storyboard
from workbench import jobs as job_module
from workbench.server import create_app


class FrameBatch(unittest.TestCase):
    def setUp(self):
        import os
        env_patch = patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        description = patch.object(frames, "describe_composition", return_value=json.loads((Path(__file__).parent / 'fixtures/staging.json').read_text(encoding='utf-8'))['transfer_start'])
        description.start()
        self.addCleanup(description.stop)

    def script(self):
        return {"aspect": "9:16", "shots": [
            {"start": index * 2, "end": (index + 1) * 2, "action": f"Object {index} moves"}
            for index in range(4)]}

    def test_oversized_frame_is_rejected_before_pixel_decode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frame.png"
            Image.new("RGB", (32, 32)).save(path)
            self.assertTrue(frames.is_valid_image(path))
            original = path.read_bytes()
            for width, height in ((16385, 1), (1, 16385), (8192, 4097)):
                with self.subTest(width=width, height=height):
                    # PNG's header carries the dimensions independently of the compressed pixels.
                    header = b"IHDR" + pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
                    path.write_bytes(original[:12] + header + pack(">I", crc32(header)) + original[33:])
                    with patch.object(PngImagePlugin.PngImageFile, "load",
                                      side_effect=AssertionError("oversized image reached pixel decode")):
                        self.assertFalse(frames.is_valid_image(path))

    def test_pause_after_submission_marker_clears_attempt_before_create(self):
        saved = {}
        attempts = []

        def record(**values):
            saved.update(values)
            if values.get("submission_unknown"):
                attempts.append(saved.get("submission_attempt"))

        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", side_effect=AssertionError("create must not run")), \
             self.assertRaises(control.JobPaused):
            frames.draw("Shot one", [], "9:16", Path("unused.png"), record=record,
                        should_pause=lambda: bool(saved.get("submission_unknown")))
        self.assertRegex(attempts[0], r"^[0-9a-f]{32}$")
        self.assertFalse(saved["submission_unknown"])
        self.assertIsNone(saved["submission_attempt"])

    def test_first_and_middle_failure_do_not_stop_remaining_frames_or_retry_failed_items(self):
        for failed in ({0: frames.ContentPolicyError("Rejected"), 2: RuntimeError("upstream unavailable")},
                       {1: RuntimeError("upstream unavailable")},
                       {0: TimeoutError()},
                       {index: RuntimeError("upstream unavailable") for index in range(4)}):
            with self.subTest(failed=list(failed)), tempfile.TemporaryDirectory() as temporary:
                job = film.Job(Path(temporary))
                script = self.script()
                segments = film.plan(script["shots"])
                pictures = {segment["idx"]: film.refs(script, segment, "shot") for segment in segments}
                attempts = []
                def draw(prompt, references, aspect, output, record, task=None, *, settle=None):
                    index = int(output.stem.split("-")[1]) - 1
                    attempts.append(index)
                    record(task=f"task-{index}")
                    self.assertTrue(all(Path(reference).is_file() for reference in references))
                    self.assertEqual(references, [])
                    if index in failed:
                        raise failed[index]
                    Image.new("RGB", (8, 8), "red").save(output)
                    return 0.1
                with patch.object(frames, "draw", side_effect=draw):
                    failures = film.stage_frames(job, script, segments, pictures)
                    self.assertEqual(set(attempts), {0, 1, 2, 3})
                    self.assertEqual(len(attempts), 4)
                    self.assertEqual(failures, [f"s1-{index + 1}" for index in failed])
                    before = len(attempts)
                    self.assertEqual(film.stage_frames(film.Job(job.dir), script, segments, pictures), failures)
                    self.assertEqual(len(attempts), before)
                saved = film.Job(job.dir).state["frames"]
                for index in failed:
                    self.assertTrue(saved[f"s1-{index + 1}"].get("error"))
                    self.assertEqual(saved[f"s1-{index + 1}"]["task"], f"task-{index}")

    def test_cli_finishes_other_frames_without_submitting_video_with_missing_frames(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            source = out / "film.json"
            source.write_text(json.dumps(self.script()))
            attempted = []
            def draw(prompt, references, aspect, output, **kwargs):
                attempted.append(output.stem)
                if output.stem == "s1-1":
                    raise frames.ContentPolicyError("Rejected")
                Image.new("RGB", (8, 8), "red").save(output)
                return 0
            with patch.object(frames, "draw", side_effect=draw), patch.object(film, "stage_prompts") as prompts, patch.object(film, "stage_generate") as video:
                self.assertEqual(film.run(out, source, "shot").resolve(), out.resolve())
            self.assertEqual(set(attempted), {"s1-1", "s1-2", "s1-3", "s1-4"})
            prompts.assert_not_called()
            video.assert_not_called()

    def test_existing_first_frame_keeps_only_board_and_character_references_for_later_frames(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            board, actor = out / "board.png", out / "actor.png"
            for path in (board, actor):
                Image.new("RGB", (8, 8), "blue").save(path)
            script = self.script()
            script.update(board=str(board), cast=[{"name": "Object", "picture": str(actor)}])
            segments = film.plan(script["shots"])
            pictures = {segment["idx"]: film.refs(script, segment, "shot") for segment in segments}
            (out / "frames").mkdir()
            Image.new("RGB", (8, 8), "red").save(out / "frames" / "s1-1.png")
            def draw(prompt, references, aspect, output, **kwargs):
                self.assertEqual(list(map(str, references)), [str(board), str(actor)])
                self.assertNotIn("另一个镜头的画面", prompt)
                Image.new("RGB", (8, 8), "red").save(output)
                return 0
            with patch.object(frames, "draw", side_effect=draw) as drawing:
                self.assertEqual(film.stage_frames(film.Job(out), script, segments, pictures), [])
            self.assertEqual(drawing.call_count, 3)

    def test_partial_pipeline_does_not_clear_dirty_segments_or_record_an_assembly(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = create_app(root / "storage", root / ".env")
            jobs = app.extensions["jobs"]
            try:
                with patch("workbench.jobs.preflight"), patch.object(jobs, "launch"):
                    response = app.test_client().post("/api/jobs", json={"kind": "film", "demo": False, "frames": "shot",
                        "film": self.script(), "output_dir": str(root / "output")}, headers={"X-Workbench": "1"})
                record = jobs.find(response.json["id"])
                out = Path(record["output_dir"])
                request_path = out / "inputs" / "request.json"
                request = json.loads(request_path.read_text())
                request["operation"] = "pipeline"
                request_path.write_text(json.dumps(request))
                record["operation"] = "pipeline"
                (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}, "frame_failures": ["s1-1"]}))
                (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": [1]}))
                child = SimpleNamespace(pid=999999, stdout=io.StringIO("partial storyboard\n"), wait=lambda: 0)
                with patch.object(job_module.subprocess, "Popen", return_value=child), patch.object(job_module, "stop_child"), \
                        patch.object(job_module, "stop_posix_descendants_on_exit"), patch("workbench.segments.record_assembly") as assembly:
                    jobs.run(record, request, dict(os.environ))
                self.assertEqual(record["status"], "succeeded", record.get("error"))
                self.assertEqual(record["operation"], "frames")
                self.assertEqual(json.loads(request_path.read_text())["operation"], "frames")
                self.assertEqual(storyboard.review_state(out)["dirty_segments"], [1])
                assembly.assert_not_called()
            finally:
                jobs.close()

    def test_partial_batch_exposes_editable_failure_without_first_frame_reference(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = create_app(root / "storage", root / ".env")
            jobs = app.extensions["jobs"]
            client = app.test_client()
            headers = {"X-Workbench": "1"}
            try:
                with patch("workbench.jobs.preflight"), patch.object(jobs, "launch"):
                    response = client.post("/api/jobs", json={"kind": "film", "demo": False, "frames": "shot",
                        "film": self.script(), "output_dir": str(root / "output")}, headers=headers)
                self.assertEqual(response.status_code, 201, response.json)
                identifier = response.json["id"]
                out = Path(response.json["output_dir"])
                request = json.loads((out / "inputs" / "request.json").read_text())
                def draw(prompt, references, aspect, output, **kwargs):
                    if output.stem == "s1-1":
                        raise frames.ContentPolicyError("Rejected")
                    if output.stem == "s1-2":
                        raise RuntimeError("upstream unavailable")
                    Image.new("RGB", (8, 8), "red").save(output)
                    return 0
                with patch.object(frames, "draw", side_effect=draw):
                    storyboard.run(request)
                jobs.find(identifier)["status"] = "succeeded"
                current = jobs.snapshot(identifier)
                self.assertEqual(current.get("frame_failures"), 2)
                self.assertFalse(current["can_continue"])
                self.assertFalse(current["can_resume_frames"])
                self.assertTrue(all(frame["editable"] for frame in current["storyboard"]))
                self.assertTrue(all(not frame["missing_references"] for frame in current["storyboard"]))
                self.assertFalse(current["storyboard"][1]["moderation_failed"])
                # Restoring the first frame later must not invent an anchor in the
                # reference list of pictures generated while it was unavailable.
                Image.new("RGB", (8, 8), "blue").save(out / "frames" / "s1-1.png")
                after = jobs.snapshot(identifier)
                self.assertEqual(after["storyboard"][2]["references"], [])
                with patch("workbench.jobs.preflight"), patch.object(jobs, "launch"):
                    response = client.post(f"/api/jobs/{identifier}/frames/s1-2",
                        json={"prompt": current["storyboard"][1]["prompt"]}, headers=headers)
                self.assertEqual(response.status_code, 200, response.json)
                request = json.loads((out / "inputs" / "request.json").read_text())
                with patch.object(frames, "draw", side_effect=lambda prompt, references, aspect, output, **kwargs:
                                  (Image.new("RGB", (8, 8), "green").save(output) or 0)):
                    storyboard.regenerate(request)
                self.assertFalse(film.Job(out).state["frames"]["s1-2"].get("error"))
            finally:
                jobs.close()


class BatchTaskRecovery(unittest.TestCase):
    def setUp(self):
        import os
        env_patch = patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        description = patch.object(frames, "describe_composition", return_value=json.loads((Path(__file__).parent / 'fixtures/staging.json').read_text(encoding='utf-8'))['transfer_start'])
        description.start()
        self.addCleanup(description.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        app = create_app(root / "storage", root / ".env")
        self.jobs = app.extensions["jobs"]
        self.addCleanup(self.jobs.close)
        self.client = app.test_client()
        self.headers = {"X-Workbench": "1"}
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post("/api/jobs", json={"kind": "film", "demo": False, "frames": "shot",
                "film": {"shots": [{"start": 0, "end": 5, "action": "A ball rolls."}]},
                "output_dir": str(root / "output")}, headers=self.headers)
        self.assertEqual(response.status_code, 201, response.json)
        self.identifier = response.json["id"]
        self.out = Path(response.json["output_dir"])
        self.request_path = self.out / "inputs" / "request.json"
        self.request = json.loads(self.request_path.read_text(encoding="utf-8"))

    def add_reference_board(self):
        board = self.out / "board.png"
        Image.new("RGB", (8, 8), "blue").save(board)
        self.request["film"]["board"] = str(board)
        (self.out / "inputs" / "film.json").write_text(json.dumps(self.request["film"]), encoding="utf-8")
        self.request_path.write_text(json.dumps(self.request), encoding="utf-8")

    def assert_preparation_failure_allows_manual_edit(self, phase):
        self.add_reference_board()
        failure = patch.object(frames.media, "shrink", side_effect=OSError("synthetic shrink failure")) if phase == "shrink" else \
            patch.object(frames, "_upload", side_effect=RuntimeError("synthetic upload failure"))
        with failure, patch.object(frames.http, "request", side_effect=AssertionError("create must not run")) as create, \
                patch.object(frames.http, "upload", side_effect=AssertionError("unexpected upload")):
            storyboard.run(self.request)
        create.assert_not_called()
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertIn(f"synthetic {phase} failure", saved["error"])
        self.assertFalse(saved.get("submission_unknown"))
        self.assertFalse(saved.get("task"))
        self.jobs.find(self.identifier)["status"] = "succeeded"
        card = self.jobs.snapshot(self.identifier)["storyboard"][0]
        self.assertTrue(card["editable"])
        self.assertTrue(card["references_editable"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A repaired image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        launch.assert_called_once()

    def test_batch_shrink_failure_before_create_allows_manual_edit(self):
        self.assert_preparation_failure_allows_manual_edit("shrink")

    def test_batch_upload_failure_before_create_allows_manual_edit(self):
        self.assert_preparation_failure_allows_manual_edit("upload")

    def test_single_frame_upload_failure_can_resume_without_marking_create_unknown(self):
        self.add_reference_board()
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        previous = target.read_bytes()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A repaired image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        with patch.object(frames, "_upload", side_effect=RuntimeError("synthetic upload failure")), \
                patch.object(frames.http, "request", side_effect=AssertionError("create must not run")) as create:
            with self.assertRaisesRegex(RuntimeError, "synthetic upload failure"):
                storyboard.regenerate(request)
        create.assert_not_called()
        pending_path = self.out / "inputs" / "frame-edit.json"
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertFalse(pending.get("submission_unknown"))
        self.assertFalse(pending.get("task"))
        self.assertEqual(target.read_bytes(), previous)
        self.jobs.find(self.identifier)["status"] = "failed"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            response = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        launch.assert_called_once()
        self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["revision"], pending["revision"])

    def test_missing_create_key_does_not_mark_an_unknown_submission(self):
        saved = {}
        with patch.object(frames.config, "apimart_key", side_effect=SystemExit("synthetic missing key")), \
                patch.object(frames.http, "request") as create:
            with self.assertRaisesRegex(SystemExit, "synthetic missing key"):
                frames.draw("A ball rolls.", [], "9:16", self.out / "candidate.png", record=lambda **values: saved.update(values))
        create.assert_not_called()
        self.assertFalse(saved.get("submission_unknown"))
        self.assertFalse(saved.get("task"))

    def failed_batch(self, terminal=False):
        polling = {"return_value": {"state": "failed", "error": "remote task failed"}} if terminal else {
            "side_effect": RuntimeError("temporary polling outage")}
        with patch.object(frames, "submit", return_value="accepted-frame-task"), patch.object(frames, "poll", **polling):
            storyboard.run(self.request)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertEqual(saved["task"], "accepted-frame-task")
        self.assertTrue(saved.get("error"))

    def test_unknown_batch_task_cannot_be_overwritten_by_a_manual_edit(self):
        self.failed_batch()
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A new image."}, headers=self.headers)
        self.assertEqual(response.status_code, 400, "An unknown cloud task was replaced by a new edit")
        launch.assert_not_called()
        self.assertFalse((self.out / "inputs" / "frame-edit.json").exists())
        snapshot = self.jobs.snapshot(self.identifier)
        self.assertTrue(snapshot["can_resume_frames"])
        self.assertFalse(snapshot["storyboard"][0]["references_editable"])

    def test_explicit_resume_only_queries_the_original_task_until_its_terminal_state(self):
        for terminal in ("done", "failed"):
            with self.subTest(terminal=terminal):
                self.failed_batch()
                with patch.object(frames, "poll", side_effect=AssertionError("ordinary rerun queried a failed item")):
                    storyboard.run(self.request)
                with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
                    response = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.json)
                resumed = json.loads(self.request_path.read_text(encoding="utf-8"))
                result = {"state": terminal, "url": "fake://image", "cny": 0.1, "error": "remote task failed"}
                with patch.object(frames, "submit", side_effect=AssertionError("paid for another image")), \
                        patch.object(frames, "poll", return_value=result) as poll, \
                        patch.object(frames.http, "download", side_effect=lambda url, output: Image.new("RGB", (8, 8)).save(output)):
                    storyboard.run(resumed)
                poll.assert_called_once_with("accepted-frame-task")
                self.jobs.find(self.identifier)["status"] = "succeeded"
                saved = film.Job(self.out).state["frames"]["s1-1"]
                self.assertEqual(saved["task"], "accepted-frame-task")
                self.assertEqual(bool(saved.get("error")), terminal == "failed")
                self.assertEqual(bool(saved.get("task_failed")), terminal == "failed")
                snapshot = self.jobs.snapshot(self.identifier)
                self.assertFalse(snapshot["can_resume_frames"])
                self.assertTrue(snapshot["storyboard"][0]["references_editable"])
                # Reset the owned fixture for the other remote terminal state.
                (self.out / "frames" / "s1-1.png").unlink(missing_ok=True)
                film.Job(self.out).put("frames", "s1-1", error=None, task_failed=False)

    def test_confirmed_remote_failure_allows_a_new_manual_generation(self):
        self.failed_batch(terminal=True)
        self.assertTrue(film.Job(self.out).state["frames"]["s1-1"].get("task_failed"))
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A new image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        with patch.object(frames, "submit", return_value="replacement-task") as create, \
                patch.object(frames, "poll", return_value={"state": "done", "url": "fake://image", "cny": 0.1}), \
                patch.object(frames.http, "download", side_effect=lambda url, output: Image.new("RGB", (8, 8)).save(output)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        create.assert_called_once()
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["task"], "replacement-task")

    def test_png_published_before_error_cleanup_can_still_resume_the_saved_task(self):
        self.failed_batch()
        Image.new("RGB", (8, 8)).save(self.out / "frames" / "s1-1.png")
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        with patch.object(frames, "submit", side_effect=AssertionError("paid for another image")), \
                patch.object(frames, "poll", return_value={"state": "done", "url": "fake://image", "cny": 0.1}) as poll, \
                patch.object(frames.http, "download", side_effect=lambda url, output: Image.new("RGB", (8, 8)).save(output)):
            storyboard.run(json.loads(self.request_path.read_text(encoding="utf-8")))
        poll.assert_called_once_with("accepted-frame-task")
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertFalse(saved.get("error"))
        self.assertIsNone(saved["submission_attempt"])
        self.jobs.find(self.identifier)["status"] = "succeeded"
        self.assertTrue(self.jobs.snapshot(self.identifier)["can_continue"])

    def test_batch_create_response_loss_cannot_be_replaced_by_a_new_manual_edit(self):
        with patch.object(frames.config, "apimart_key", return_value="synthetic"), \
                patch.object(frames.http, "request", side_effect=RuntimeError("acceptance response lost")) as create:
            storyboard.run(self.request)
            self.jobs.find(self.identifier)["status"] = "succeeded"
            with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
                response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                    json={"prompt": "A new image."}, headers=self.headers)
            self.assertEqual(response.status_code, 400, "An unknown accepted image may be submitted twice")
            storyboard.run(self.request)
        self.assertEqual(create.call_count, 1)
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertTrue(saved.get("submission_unknown"))
        self.assertFalse(saved.get("task"))
        self.assertFalse(self.jobs.snapshot(self.identifier)["storyboard"][0]["references_editable"])

    def test_single_frame_create_response_loss_cannot_repeat_a_paid_submission_on_resume(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        previous = target.read_bytes()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A new image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        with patch.object(frames.config, "apimart_key", return_value="synthetic"), \
                patch.object(frames.http, "request", side_effect=RuntimeError("acceptance response lost")) as create:
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    storyboard.regenerate(request)
        self.assertEqual(create.call_count, 1, "Single-frame resume submitted another paid image")
        self.assertEqual(target.read_bytes(), previous)

    def test_explicit_image_submission_rejection_does_not_leave_an_unknown_submission(self):
        saved = {}
        with patch.object(frames.config, "apimart_key", return_value="synthetic"), \
                patch.object(frames.http, "request", return_value={"error": {"code": "insufficient_balance"}}):
            with self.assertRaises(RuntimeError):
                frames.draw("A ball rolls.", [], "9:16", self.out / "candidate.png", record=lambda **values: saved.update(values))
        self.assertIs(saved.get("submission_unknown"), False)
        self.assertIsNone(saved["submission_attempt"])
        self.assertFalse(saved.get("task"))
        self.assertFalse((self.out / "candidate.png").exists())

    def test_plain_text_auth_rejection_keeps_batch_failure_manually_editable(self):
        for status, reason in ((401, "Unauthorized"), (403, "Forbidden")):
            with self.subTest(status=status):
                job = film.Job(self.out)
                job.state["frames"] = {}
                job.save()
                error = urllib.error.HTTPError("https://api.example/images/generations", status, reason, {},
                                               io.BytesIO(reason.encode()))
                self.addCleanup(error.close)
                with patch.object(frames.config, "apimart_key", return_value="synthetic"), \
                        patch("urllib.request.urlopen", side_effect=error) as opened:
                    storyboard.run(self.request)
                opened.assert_called_once()
                saved = film.Job(self.out).state["frames"]["s1-1"]
                self.assertIn(reason, saved["error"])
                self.assertFalse(saved.get("submission_unknown"))
                self.assertFalse(saved.get("task"))
                self.jobs.find(self.identifier)["status"] = "succeeded"
                card = self.jobs.snapshot(self.identifier)["storyboard"][0]
                self.assertTrue(card["editable"])
                self.assertTrue(card["references_editable"])
                with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
                    response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                        json={"prompt": "A repaired image."}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.json)
                launch.assert_called_once()

    def test_single_frame_resume_stops_at_remote_failure_until_a_new_manual_edit(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        previous = target.read_bytes()
        film.Job(self.out).put("frames", "s1-1", prompt="previously rejected", moderation_error="older content rejection")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A new image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        with patch.object(frames, "submit", return_value="failed-image-task") as create:
            with patch.object(frames, "poll", side_effect=RuntimeError("temporary polling outage")):
                with self.assertRaises(RuntimeError):
                    storyboard.regenerate(request)
            with patch.object(frames, "poll", return_value={"state": "failed", "error": "remote task failed"}):
                for _ in range(2):
                    with self.assertRaises(RuntimeError):
                        storyboard.regenerate(request)
        self.assertEqual(create.call_count, 1, "Recovering a failed task silently paid for a new image")
        self.assertEqual(target.read_bytes(), previous)
        self.jobs.find(self.identifier)["status"] = "failed"
        snapshot = self.jobs.snapshot(self.identifier)
        self.assertTrue(snapshot["storyboard"][0]["references_editable"])
        self.assertFalse(snapshot["storyboard"][0]["moderation_failed"], "An older moderation error leaked into the new ordinary failure")
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A new image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)

    def test_resume_reconciles_terminal_pending_before_accepting_a_new_manual_edit(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        previous = target.read_bytes()
        for moderation_error in (None, "content_policy_violation"):
            with self.subTest(moderation_error=moderation_error):
                film.Job(self.out).put("frames", "s1-1", prompt="original", file=str(target), task="original-task",
                    error=None, moderation_error=None, failed_prompt=None, task_failed=False)
                self.jobs.find(self.identifier)["status"] = "succeeded"
                with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
                    response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                        json={"prompt": "A new image."}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.json)

                pending_path = self.out / "inputs" / "frame-edit.json"
                pending = json.loads(pending_path.read_text(encoding="utf-8"))
                pending.update(task="failed-image-task", task_failed=True,
                    error="remote task failed", moderation_error=moderation_error)
                pending_path.write_text(json.dumps(pending), encoding="utf-8")
                request = json.loads(self.request_path.read_text(encoding="utf-8"))
                self.jobs.find(self.identifier)["status"] = "interrupted"
                with patch.object(frames, "submit", side_effect=AssertionError("paid for another image")):
                    for _ in range(2):
                        with self.assertRaises(RuntimeError):
                            storyboard.regenerate(request)
                saved = film.Job(self.out).state["frames"]["s1-1"]
                self.assertTrue(saved.get("error"), "Pending terminal state was never mirrored to the frame")
                self.assertEqual(saved["task"], "failed-image-task")
                self.assertEqual(saved["moderation_error"], moderation_error)
                self.assertEqual(target.read_bytes(), previous)
                with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
                    response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                        json={"prompt": "Another image."}, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.json)


    def test_moderation_classification_survives_interruption_while_recording_terminal_state(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                json={"prompt": "A new image."}, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        pending_path = self.out / "inputs" / "frame-edit.json"
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        pending["task"] = "rejected-task"
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        write_json = storyboard.write_json
        def interrupt_after_terminal_write(path, values):
            write_json(path, values)
            if Path(path) == pending_path and values.get("task_failed"):
                raise SystemExit("process interrupted after terminal publication")
        with patch.object(storyboard, "write_json", side_effect=interrupt_after_terminal_write), \
                patch.object(frames, "poll", return_value={"state": "failed", "error": "content_policy_violation", "moderation_failed": True}):
            with self.assertRaises(SystemExit):
                storyboard.regenerate(request)
        with patch.object(frames, "submit", side_effect=AssertionError("paid for another image")):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(request)
        self.jobs.find(self.identifier)["status"] = "interrupted"
        self.assertTrue(self.jobs.snapshot(self.identifier)["storyboard"][0]["moderation_failed"])

    def test_single_frame_submission_rejected_allows_edit_frame_and_settles(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Invalid prompt"}, headers=self.headers)
        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", return_value={"error": {"code": "invalid_request_error", "message": "bad prompt"}}):
            with self.assertRaises(frames.SubmissionRejected):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        self.assertTrue(self.jobs.snapshot(self.identifier)["storyboard"][0]["editable"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Corrected prompt"}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        with patch.object(frames, "draw", side_effect=lambda *a, **k: (Image.new("RGB", (8, 8), "green").save(a[3]) or 0.1)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["prompt"], "Corrected prompt")
        self.assertTrue(json.loads((self.out / "inputs/frame-edit.json").read_text())["applied"])

    def test_stopped_video_stage_with_no_unresolved_tasks_allows_storyboard_frame_edit(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        film.Job(self.out).put("frames", "s1-1", prompt="initial", file=str(target))
        film.Job(self.out).put("segs", "0", task="failed-seg", terminal_failed=True, error="bad frame")
        req = json.loads(self.request_path.read_text(encoding="utf-8"))
        req["operation"] = "pipeline"
        self.request_path.write_text(json.dumps(req), encoding="utf-8")
        self.jobs.find(self.identifier).update(status="failed", operation="pipeline")
        self.assertTrue(self.jobs.snapshot(self.identifier)["storyboard"][0]["editable"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Repaired frame"}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)

    def test_single_frame_unknown_submission_blocks_replacement_edit(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "New image."}, headers=self.headers)
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        with patch.object(frames.config, "apimart_key", return_value="synthetic"), \
             patch.object(frames.http, "request", side_effect=RuntimeError("lost")):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(request)
        self.jobs.find(self.identifier)["status"] = "failed"
        pending_path = self.out / "inputs" / "frame-edit.json"
        before = pending_path.read_bytes()
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            response = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Replacement."}, headers=self.headers)
        self.assertEqual(response.status_code, 400)
        launch.assert_not_called()
        self.assertEqual(pending_path.read_bytes(), before)

    def test_single_frame_terminal_failure_replacement_settles_row(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "First edit"}, headers=self.headers)
        with patch.object(frames, "submit", return_value="failed-task"), \
             patch.object(frames, "poll", return_value={"state": "failed", "error": "boom"}):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Second edit"}, headers=self.headers)
        self.assertEqual(res.status_code, 200)
        with patch.object(frames, "submit", return_value="ok-task"), \
             patch.object(frames, "poll", return_value={"state": "done", "url": "https://cdn.example/img.png", "cny": 0.1}), \
             patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "green").save(p)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertEqual(saved["task"], "ok-task")
        self.assertFalse(saved["task_failed"])
        self.assertIsNone(saved["error"])
        self.assertTrue(json.loads((self.out / "inputs/frame-edit.json").read_text())["applied"])

    def test_single_frame_pre_task_failure_resume_settles_same_revision(self):
        self.add_reference_board()
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Repaired."}, headers=self.headers)
        pending_path = self.out / "inputs" / "frame-edit.json"
        rev = json.loads(pending_path.read_text(encoding="utf-8"))["revision"]
        with patch.object(frames, "_upload", side_effect=RuntimeError("upload error")):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.assertEqual(self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers).status_code, 200)
        with patch.object(frames, "_upload", return_value="https://img/ref.jpg"), \
             patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", side_effect=[{"data": [{"task_id": "t-1"}]}, {"data": {"status": "completed", "cost": 0.01, "result": {"images": [{"url": ["https://img/out.png"]}]}}}]), \
             patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "blue").save(p)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        after = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual(after["revision"], rev)
        self.assertTrue(after["applied"])
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["prompt"], "Repaired.")

    def test_interrupted_inflight_frame_edit_blocks_video_ops_and_replacement_edit(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "in-flight"}, headers=self.headers)
        pending_path = self.out / "inputs" / "frame-edit.json"
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        pending["task"] = "inflight-apimart-task"
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        self.jobs.find(self.identifier)["status"] = "interrupted"
        snap = self.jobs.snapshot(self.identifier)
        self.assertFalse(snap["review"]["ready"])
        self.assertTrue(snap["storyboard"][0]["task_pending"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "overwrite"}, headers=self.headers)
        self.assertEqual(res.status_code, 400)

    def test_interrupted_unsubmitted_frame_edit_remains_editable_and_retains_draft_prompt(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Unsubmitted draft prompt"}, headers=self.headers)
        self.jobs.find(self.identifier)["status"] = "interrupted"
        card = self.jobs.snapshot(self.identifier)["storyboard"][0]
        self.assertTrue(card["editable"])
        self.assertEqual(card["prompt"], "Unsubmitted draft prompt")

    def _enable_two_shots(self):
        self.request["film"]["shots"] = [
            {"start": 0, "end": 2, "action": "Shot one"},
            {"start": 2, "end": 4, "action": "Shot two"},
        ]
        (self.out / "inputs/film.json").write_text(json.dumps(self.request["film"]), encoding="utf-8")
        self.request_path.write_text(json.dumps(self.request), encoding="utf-8")
        (self.out / "frames").mkdir(exist_ok=True)
        for key, color in (("s1-1", "red"), ("s1-2", "green")):
            img = self.out / "frames" / f"{key}.png"
            Image.new("RGB", (8, 8), color).save(img)
            film.Job(self.out).put("frames", key, prompt=f"prompt-{key}", file=str(img), cny=0.1, task=f"init-{key}")

    def test_unsubmitted_frame_edit_replaced_by_other_frame_settles_other_and_keeps_first(self):
        self._enable_two_shots()
        first_bytes = (self.out / "frames/s1-1.png").read_bytes()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Draft s1-1"}, headers=self.headers)
        self.jobs.find(self.identifier)["status"] = "interrupted"
        # Because job was interrupted on frame s1-1, s1-2 is editable once status is succeeded or if video stage stopped;
        # test replacing unapplied unsubmitted s1-1 with s1-2 when status is succeeded:
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-2", json={"prompt": "Edited s1-2"}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        with patch.object(frames, "draw", side_effect=lambda *a, **k: (Image.new("RGB", (8, 8), "blue").save(a[3]) or 0.1)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.assertEqual((self.out / "frames/s1-1.png").read_bytes(), first_bytes)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["prompt"], "prompt-s1-1")
        self.assertEqual(film.Job(self.out).state["frames"]["s1-2"]["prompt"], "Edited s1-2")
        self.assertTrue(json.loads((self.out / "inputs/frame-edit.json").read_text())["applied"])

    def test_single_frame_unknown_submission_rejects_http_resume(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        orig = target.read_bytes()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Ambiguous"}, headers=self.headers)
        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", side_effect=RuntimeError("lost")):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        snap = self.jobs.snapshot(self.identifier)
        self.assertFalse(snap["can_resume_video"])
        before = (self.out / "inputs/frame-edit.json").read_bytes()
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            res = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(res.status_code, 400)
        launch.assert_not_called()
        self.assertEqual((self.out / "inputs/frame-edit.json").read_bytes(), before)
        self.assertEqual(target.read_bytes(), orig)

    def test_single_frame_unknown_submission_blocks_editing_other_frame(self):
        self._enable_two_shots()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Ambiguous"}, headers=self.headers)
        pending_path = self.out / "inputs/frame-edit.json"
        pending = json.loads(pending_path.read_text())
        pending["submission_unknown"] = True
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        before = pending_path.read_bytes()
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-2", json={"prompt": "Other"}, headers=self.headers)
        self.assertEqual(res.status_code, 400)
        launch.assert_not_called()
        self.assertEqual(pending_path.read_bytes(), before)

    def test_interrupted_inflight_frame_edit_resumes_via_http_and_settles(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        film.Job(self.out).put("frames", "s1-1", prompt="initial", file=str(target), cny=0.2, task="init-t")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Inflight edit"}, headers=self.headers)
        pending_path = self.out / "inputs/frame-edit.json"
        pending = json.loads(pending_path.read_text())
        pending["task"] = "saved-cloud-task"
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        self.jobs.find(self.identifier)["status"] = "interrupted"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        with patch.object(frames, "submit", side_effect=AssertionError("resubmitted paid image")), \
             patch.object(frames, "poll", return_value={"state": "done", "url": "https://cdn.example/f.png", "cny": 0.3}), \
             patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "blue").save(p)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        saved = film.Job(self.out).state["frames"]["s1-1"]
        self.assertAlmostEqual(saved["cny"], 0.5)
        self.assertIn(1, storyboard.review_state(self.out)["dirty_segments"])
        self.assertTrue(json.loads(pending_path.read_text())["applied"])

    def test_inflight_frame_edit_blocks_editing_other_frame(self):
        self._enable_two_shots()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Inflight"}, headers=self.headers)
        pending_path = self.out / "inputs/frame-edit.json"
        pending = json.loads(pending_path.read_text())
        pending["task"] = "inflight-task-1"
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        before = pending_path.read_bytes()
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-2", json={"prompt": "Other"}, headers=self.headers)
        self.assertEqual(res.status_code, 400)
        launch.assert_not_called()
        self.assertEqual(pending_path.read_bytes(), before)

    def test_single_frame_terminal_failure_rejects_http_resume(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        orig = target.read_bytes()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Terminal"}, headers=self.headers)
        with patch.object(frames, "submit", return_value="dead-task"), \
             patch.object(frames, "poll", return_value={"state": "failed", "error": "boom"}):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        snap = self.jobs.snapshot(self.identifier)
        self.assertFalse(snap["can_resume_video"])
        before = (self.out / "inputs/frame-edit.json").read_bytes()
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            res = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(res.status_code, 400)
        launch.assert_not_called()
        self.assertEqual((self.out / "inputs/frame-edit.json").read_bytes(), before)
        self.assertEqual(target.read_bytes(), orig)

    def test_terminal_frame_edit_reconciles_to_state_before_other_frame_replaces_pending(self):
        self._enable_two_shots()
        film.Job(self.out).put("frames", "s1-2", error="s1-2 failed earlier", task_failed=True)
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Crash terminal"}, headers=self.headers)
        pending_path = self.out / "inputs/frame-edit.json"
        pending = json.loads(pending_path.read_text())
        pending.update(task="dead-s1-1", task_failed=True, error="remote GPU crash")
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        self.jobs.find(self.identifier)["status"] = "interrupted"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-2", json={"prompt": "Fix s1-2"}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        with patch.object(frames, "draw", side_effect=lambda *a, **k: (Image.new("RGB", (8, 8), "yellow").save(a[3]) or 0.1)):
            storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        saved_s1 = film.Job(self.out).state["frames"]["s1-1"]
        self.assertTrue(saved_s1.get("task_failed"), "Unreconciled terminal failure on s1-1 was erased when editing s1-2")
        self.assertEqual(saved_s1.get("task"), "dead-s1-1")
        self.assertTrue(saved_s1.get("error"))
        self.assertTrue(json.loads(pending_path.read_text())["applied"])

    def test_settled_failed_single_frame_edit_allows_resuming_inflight_or_unstarted_sibling_frames(self):
        self.request["film"]["shots"] = [
            {"start": 0, "end": 2, "action": "Shot one"},
            {"start": 2, "end": 4, "action": "Shot two"},
        ]
        (self.out / "inputs/film.json").write_text(json.dumps(self.request["film"]), encoding="utf-8")
        self.request_path.write_text(json.dumps(self.request), encoding="utf-8")
        (self.out / "frames").mkdir(exist_ok=True)
        film.Job(self.out).put("frames", "s1-1", prompt="bad", error="failed", task_failed=True)
        film.Job(self.out).put("frames", "s1-2", prompt="good", task="inflight-s1-2", error="poll lost")
        self.jobs.find(self.identifier)["status"] = "failed"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry s1-1"}, headers=self.headers)
        with patch.object(frames, "submit", return_value="dead-retry"), \
             patch.object(frames, "poll", return_value={"state": "failed", "error": "still failing"}):
            with self.assertRaises(RuntimeError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        snap = self.jobs.snapshot(self.identifier)
        self.assertTrue(snap["can_resume_frames"], "Sibling in-flight frame task must remain resumable after failed single-frame edit")
        self.assertTrue(snap["can_resume_video"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        resumed_req = json.loads(self.request_path.read_text(encoding="utf-8"))
        self.assertEqual(resumed_req["operation"], "frames")
        self.assertTrue(resumed_req.get("resume_frame_tasks"))
        with patch.object(frames, "submit", side_effect=AssertionError("resubmitted dead s1-1")), \
             patch.object(frames, "poll", return_value={"state": "done", "url": "https://cdn.example/s2.png", "cny": 0.1}) as poll_mock, \
             patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "green").save(p)):
            storyboard.run(resumed_req)
        poll_mock.assert_called_once_with("inflight-s1-2")
        self.assertTrue((self.out / "frames/s1-2.png").is_file())
        self.assertTrue(film.Job(self.out).state["frames"]["s1-1"].get("task_failed"))

    def test_cli_film_resume_polls_inflight_frame_tasks_and_pre_task_frame_edit_allows_sibling_resume(self):
        import importlib.util
        import sys
        spec = importlib.util.spec_from_file_location("h3ref_cli_mod", Path(__file__).resolve().parents[1] / "h3ref.py")
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        with tempfile.TemporaryDirectory() as tmp:
            cli_dir = Path(tmp) / "cli-job"
            cli_dir.mkdir()
            film_file = Path(tmp) / "film.json"
            film_file.write_text(json.dumps({"aspect": "9:16", "shots": [{"start": 0, "end": 5, "action": "walk"}]}), encoding="utf-8")
            job = film.Job(cli_dir)
            job.state.update(film_path=str(film_file), mode="shot")
            job.put("frames", "s1-1", prompt="saved p", task="cli-inflight-frame", error="poll lost", reference_paths=[])
            job.save()
            with patch.object(sys, "argv", ["h3ref.py", "film", str(cli_dir)]), \
                 patch.object(frames, "submit", side_effect=AssertionError("resubmitted")), \
                 patch.object(frames, "poll", return_value={"state": "done", "url": "https://cdn.example/f.png", "cny": 0.1}) as cli_poll, \
                 patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "red").save(p)), \
                 patch.object(film, "stage_prompts"), patch.object(film, "stage_generate"), \
                 patch.object(film.media, "join", side_effect=lambda ps, p, **kwargs: p.write_bytes(b"mp4")), \
                 patch.object(film.media, "duration", return_value=5):
                job.put("segs", "0", file=str(cli_dir / "clips/seg1.mp4"), cny=1)
                (cli_dir / "clips").mkdir()
                (cli_dir / "clips/seg1.mp4").write_bytes(b"mp4")
                cli_mod.main()
            cli_poll.assert_called_once_with("cli-inflight-frame")
            self.assertTrue((cli_dir / "frames/s1-1.png").is_file())

        # Pre-task 402 single-frame edit failure on s1-1 while s1-2 has task_pending allows /resume to settle s1-2
        self.request["film"]["shots"] = [
            {"start": 0, "end": 2, "action": "Shot one"},
            {"start": 2, "end": 4, "action": "Shot two"},
        ]
        (self.out / "inputs/film.json").write_text(json.dumps(self.request["film"]), encoding="utf-8")
        self.request_path.write_text(json.dumps(self.request), encoding="utf-8")
        (self.out / "frames").mkdir(exist_ok=True)
        film.Job(self.out).put("frames", "s1-1", prompt="bad", error="402 balance")
        film.Job(self.out).put("frames", "s1-2", prompt="good", task="inflight-s1-2-pre", error="poll lost")
        self.jobs.find(self.identifier)["status"] = "failed"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry 402"}, headers=self.headers)
        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", return_value={"error": {"code": 402, "message": "insufficient balance"}}):
            with self.assertRaises(frames.SubmissionRejected):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        snap = self.jobs.snapshot(self.identifier)
        self.assertTrue(snap["can_resume_frames"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        with patch.object(frames, "submit", side_effect=AssertionError("resubmitted s1-1")), \
             patch.object(frames, "poll", return_value={"state": "done", "url": "https://cdn.example/s2.png", "cny": 0.1}) as poll_s2, \
             patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "green").save(p)):
            storyboard.run(json.loads(self.request_path.read_text(encoding="utf-8")))
        poll_s2.assert_called_once_with("inflight-s1-2-pre")
        self.assertTrue((self.out / "frames/s1-2.png").is_file())

    def test_pre_task_frame_edit_on_completed_frame_does_not_repoll_old_task_during_sibling_resume(self):
        self.request["film"]["shots"] = [
            {"start": 0, "end": 2, "action": "Shot one"},
            {"start": 2, "end": 4, "action": "Shot two"},
        ]
        (self.out / "inputs/film.json").write_text(json.dumps(self.request["film"]), encoding="utf-8")
        self.request_path.write_text(json.dumps(self.request), encoding="utf-8")
        (self.out / "frames").mkdir(exist_ok=True)
        s1_img = self.out / "frames/s1-1.png"
        Image.new("RGB", (8, 8), "red").save(s1_img)
        original_bytes = s1_img.read_bytes()
        film.Job(self.out).put("frames", "s1-1", prompt="Original s1-1", file=str(s1_img), cny=0.1,
                               task="done-old-s1-1", error=None, task_failed=False)
        film.Job(self.out).put("frames", "s1-2", prompt="Good s1-2", task="inflight-s1-2", error="poll lost")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1",
                                   json={"prompt": "Ungenerated 402 prompt"}, headers=self.headers)
        self.assertEqual(res.status_code, 200, res.json)
        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", return_value={"error": {"code": 402, "message": "insufficient balance"}}):
            with self.assertRaises(frames.SubmissionRejected):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.assertEqual(self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers).status_code, 200)
        polled = []
        with patch.object(frames, "submit", side_effect=AssertionError("resubmitted")), \
             patch.object(frames, "poll", side_effect=lambda t: polled.append(t) or {"state": "done", "url": "https://cdn.example/s2.png", "cny": 0.1}), \
             patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "green").save(p)):
            storyboard.run(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.assertEqual(polled, ["inflight-s1-2"])
        self.assertEqual(s1_img.read_bytes(), original_bytes)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["prompt"], "Original s1-1")

    def test_cli_film_rerun_with_explicit_film_flag_polls_inflight_frame_tasks(self):
        import importlib.util
        import sys
        spec = importlib.util.spec_from_file_location("h3ref_cli_flag_mod", Path(__file__).resolve().parents[1] / "h3ref.py")
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)
        with tempfile.TemporaryDirectory() as tmp:
            cli_dir = Path(tmp) / "cli-flag-job"
            cli_dir.mkdir()
            film_file = Path(tmp) / "film.json"
            film_file.write_text(json.dumps({"aspect": "9:16", "shots": [{"start": 0, "end": 5, "action": "walk"}]}), encoding="utf-8")
            job = film.Job(cli_dir)
            job.state.update(film_path=str(film_file), mode="shot")
            job.put("frames", "s1-1", prompt="saved p", task="cli-flag-inflight", error="poll lost", reference_paths=[])
            (cli_dir / "clips").mkdir()
            (cli_dir / "clips/seg1.mp4").write_bytes(b"mp4")
            job.put("segs", "0", file=str(cli_dir / "clips/seg1.mp4"), cny=1)
            job.save()
            with patch.object(sys, "argv", ["h3ref.py", "film", str(cli_dir), "--film", str(film_file)]), \
                 patch.object(frames, "submit", side_effect=AssertionError("resubmitted")), \
                 patch.object(frames, "poll", return_value={"state": "done", "url": "https://cdn.example/f.png", "cny": 0.1}) as cli_poll, \
                 patch.object(frames.http, "download", side_effect=lambda u, p: Image.new("RGB", (8, 8), "red").save(p)), \
                 patch.object(film, "stage_prompts"), patch.object(film, "stage_generate"), \
                 patch.object(film.media, "join", side_effect=lambda ps, p, **kwargs: p.write_bytes(b"mp4")), \
                 patch.object(film.media, "duration", return_value=5):
                cli_mod.main()
            cli_poll.assert_called_once_with("cli-flag-inflight")
            self.assertTrue((cli_dir / "frames/s1-1.png").is_file())

    def test_unlock_batch_frame_submission_unknown_enables_manual_regeneration(self):
        film.Job(self.out).put(
            "frames", "s1-1",
            prompt="Shot one",
            submission_unknown=True,
            error="TransportError: https://api.apimart.ai/v1/images/generations: URLError: [SSL: UNEXPECTED_EOF_WHILE_READING]",
        )
        self.jobs.find(self.identifier)["status"] = "succeeded"
        before_state = (self.out / "state.json").read_bytes()

        # Before unlock: card is locked and regeneration is blocked
        snap_before = self.jobs.snapshot(self.identifier)
        self.assertTrue(snap_before["storyboard"][0]["submission_unknown"])
        self.assertFalse(snap_before["storyboard"][0]["editable"])
        lock_id = snap_before["storyboard"][0]["unlock_token"]
        self.assertRegex(lock_id, r"^[0-9a-f]{24}$")
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            blocked = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry"}, headers=self.headers)
        self.assertEqual(blocked.status_code, 400)
        launch.assert_not_called()

        # Missing / false / non-bool / extra fields must be rejected without touching state
        for bad_payload in ({}, {"confirmed_not_accepted": False}, {"confirmed_not_accepted": "true"},
                            {"confirmed_not_accepted": True, "unlock_token": lock_id, "extra": 1}):
            res = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1/unlock", json=bad_payload, headers=self.headers)
            self.assertEqual(res.status_code, 400, bad_payload)
        self.assertEqual((self.out / "state.json").read_bytes(), before_state)

        # Explicit confirmation unlocks without launching a paid task
        with patch.object(self.jobs, "launch") as launch:
            unlocked = self.client.post(
                f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
                json={"confirmed_not_accepted": True, "unlock_token": lock_id},
                headers=self.headers,
            )
        self.assertEqual(unlocked.status_code, 200, unlocked.json)
        launch.assert_not_called()
        frame = unlocked.json["storyboard"][0]
        self.assertFalse(frame["submission_unknown"])
        self.assertIsNone(frame["unlock_token"])
        self.assertTrue(frame["editable"])
        self.assertTrue(frame["references_editable"])
        self.assertIn("UNEXPECTED_EOF_WHILE_READING", frame["error"])
        self.assertIn("s1-1", unlocked.json["logs"])

        # Unlocking again fails cleanly
        again = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(again.status_code, 400)

        # Manual regeneration from the card now succeeds
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            regen = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry shot one"}, headers=self.headers)
        self.assertEqual(regen.status_code, 200, regen.json)
        launch.assert_called_once()

    def test_unlock_batch_frame_without_error_sets_fallback_and_enables_edit(self):
        film.Job(self.out).put("frames", "s1-1", prompt="Shot one", submission_unknown=True)
        self.jobs.find(self.identifier)["status"] = "interrupted"
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]

        unlocked = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(unlocked.status_code, 200, unlocked.json)
        frame = unlocked.json["storyboard"][0]
        self.assertFalse(frame["submission_unknown"])
        self.assertTrue(frame["error"])
        self.assertTrue(frame["editable"])
        self.assertTrue(frame["references_editable"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            regen = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry after crash"}, headers=self.headers)
        self.assertEqual(regen.status_code, 200, regen.json)
        launch.assert_called_once()

    def _unknown_batch_unlock(self, status="interrupted"):
        film.Job(self.out).put("frames", "s1-1", prompt="Shot one", task=None, submission_unknown=True, submission_attempt="a1")
        record = self.jobs.find(self.identifier)
        record.update(status=status, has_unsettled_tasks=True, state_unreadable=False)
        self.jobs.save(record)
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
        return f"/api/jobs/{self.identifier}/frames/s1-1/unlock", {
            "confirmed_not_accepted": True, "unlock_token": lock_id,
        }

    def test_unlock_rejects_stale_batch_attempt(self):
        url, payload = self._unknown_batch_unlock()
        stale_lock_id = payload["unlock_token"]
        film.Job(self.out).put("frames", "s1-1", submission_attempt="a2")
        state_path = self.out / "state.json"
        before_state = state_path.read_bytes()
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
        self.assertNotEqual(stale_lock_id, lock_id)

        response = self.client.post(url, json=payload, headers={**self.headers, "Accept-Language": "en"})
        self.assertEqual(response.status_code, 400, response.json)
        self.assertEqual(response.json["error"], storyboard.message("frame_unlock_stale", "en", frame="s1-1"))
        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual(self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"], lock_id)

    def _add_unknown_frame_edit(self):
        pending_path = self.out / "inputs" / "frame-edit.json"
        pending_path.write_text(json.dumps({
            "key": "s1-1", "prompt": "Edited shot", "applied": False, "task": None,
            "submission_unknown": True, "submission_attempt": "edit-a1",
        }), encoding="utf-8")
        return pending_path

    def test_unlock_clears_both_unknown_submissions(self):
        url, payload = self._unknown_batch_unlock()
        pending_path = self._add_unknown_frame_edit()
        payload["unlock_token"] = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
        self.assertRegex(payload["unlock_token"], r"^[0-9a-f]{24}$")

        response = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.json)
        pending = json.loads(pending_path.read_bytes())
        batch = film.Job(self.out).state["frames"]["s1-1"]
        lang = self.jobs.find(self.identifier)["lang"]
        for saved in (pending, batch):
            self.assertIs(saved["submission_unknown"], False)
            self.assertIsNone(saved["submission_attempt"])
            self.assertEqual(saved["error"], storyboard.message("frame_submission_unlocked", lang))
        self.assertIs(pending["submission_unlocked"], True)
        self.assertIsNone(response.json["storyboard"][0]["unlock_token"])
        log_path = self.jobs.storage / "jobs" / f"{self.identifier}.log"
        self.assertIn(storyboard.message("frame_submission_unlocked_log", lang, frame="s1-1"),
                      log_path.read_text(encoding="utf-8"))

    def test_unlock_rejects_single_source_token_when_both_submissions_unknown(self):
        url, payload = self._unknown_batch_unlock()
        pending_path = self._add_unknown_frame_edit()
        state_path = self.out / "state.json"
        before_pending = pending_path.read_bytes()
        before_state = state_path.read_bytes()
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
        self.assertNotEqual(payload["unlock_token"], lock_id)

        response = self.client.post(url, json=payload, headers={**self.headers, "Accept-Language": "en"})
        self.assertEqual(response.status_code, 400, response.json)
        self.assertEqual(response.json["error"], storyboard.message("frame_unlock_stale", "en", frame="s1-1"))
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual(self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"], lock_id)

    def test_unlock_paused_or_stopped_batch_allows_delete_and_downgrade(self):
        from scripts.prepare_downgrade import prepare_downgrade

        job_url = f"/api/jobs/{self.identifier}"
        for status in ("paused", "stopped"):
            with self.subTest(status=status):
                url, payload = self._unknown_batch_unlock(status)
                blocked = self.client.delete(job_url, headers=self.headers)
                self.assertEqual(blocked.status_code, 400, blocked.json)
                self.assertEqual(blocked.json["code"], "job_delete_unsettled_tasks")
                _, _, blockers = prepare_downgrade(self.jobs.storage, dry_run=True)
                self.assertIn("unknown frame submissions", " ".join(blockers))
                unlocked = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(unlocked.status_code, 200, unlocked.json)
                self.assertEqual(unlocked.json["status"], status)
                self.assertFalse(unlocked.json["has_unsettled_tasks"])
                self.assertTrue(unlocked.json["storyboard"][0]["editable"])
                _, _, blockers = prepare_downgrade(self.jobs.storage, dry_run=True)
                self.assertEqual(blockers, [])
        self.assertEqual(self.client.delete(job_url, headers=self.headers).status_code, 200)

    @unittest.skipIf(os.name == "nt", "POSIX worker.lock")
    def test_unlock_requires_exclusive_worker_lock_even_after_availability_check(self):
        url, payload = self._unknown_batch_unlock()
        state = self.out / "state.json"
        original = state.read_bytes()
        with job_module._acquire_posix_worker_lock(self.out):
            refused = self.client.post(url, json=payload, headers=self.headers)
            self.assertEqual(refused.status_code, 400, refused.json)
            self.assertEqual(refused.json.get("code"), "alive")
            # Also model a detached worker acquiring the lock after the server's busy check.
            with patch.object(self.jobs, "available"):
                refused = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(refused.status_code, 400)
                self.assertEqual(refused.json["code"], "alive")
        self.assertEqual(state.read_bytes(), original)

    @unittest.skipIf(os.name == "nt", "directory symlink creation requires privileges")
    def test_unlock_refuses_symlinked_inputs(self):
        url, payload = self._unknown_batch_unlock()
        inputs = self.request_path.parent
        moved = self.out.parent / "moved-inputs"
        inputs.rename(moved)
        inputs.symlink_to(moved, target_is_directory=True)
        state = self.out / "state.json"
        original = state.read_bytes()
        refused = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(state.read_bytes(), original)

    def test_unlock_refuses_request_identity_mismatch(self):
        url, payload = self._unknown_batch_unlock()
        state = self.out / "state.json"
        original = state.read_bytes()
        self.request_path.write_text(json.dumps({**self.request, "operation": "frame"}), encoding="utf-8")
        refused = self.client.post(url, json=payload, headers=self.headers)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(state.read_bytes(), original)

    def test_unlock_rejects_cross_origin_and_corrupt_edit_without_touching_state(self):
        url, payload = self._unknown_batch_unlock()
        state = self.out / "state.json"
        original = state.read_bytes()
        denied = self.client.post(url, json=payload, headers={**self.headers, "Origin": "https://example.test"})
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(denied.mimetype, "application/problem+json")
        pending = self.out / "inputs" / "frame-edit.json"
        for corrupt in ("{", "[]", "null"):
            with self.subTest(corrupt=corrupt):
                pending.write_text(corrupt, encoding="utf-8")
                refused = self.client.post(url, json=payload, headers=self.headers)
                self.assertEqual(refused.status_code, 400)
                snapshot = self.jobs.snapshot(self.identifier)
                self.assertTrue(snapshot["state_unreadable"])
                self.assertFalse(any(card["unlock_token"] for card in snapshot["storyboard"]))
                self.assertEqual(state.read_bytes(), original)

    def test_unlock_single_frame_edit_submission_unknown_allows_manual_retry_only(self):
        target = self.out / "frames" / "s1-1.png"
        target.parent.mkdir()
        Image.new("RGB", (8, 8), "red").save(target)
        orig = target.read_bytes()
        film.Job(self.out).put("frames", "s1-1", prompt="Original", file=str(target), cny=0.2, task="done-old-task")
        state_path = self.out / "state.json"
        before_state = state_path.read_bytes()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Ambiguous"}, headers=self.headers)
        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", side_effect=frames.http.TransportError("SSL EOF")):
            with self.assertRaises(frames.http.TransportError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"

        snap_before = self.jobs.snapshot(self.identifier)
        self.assertFalse(snap_before["can_resume_video"])
        self.assertTrue(snap_before["storyboard"][0]["submission_unknown"])
        self.assertFalse(snap_before["storyboard"][0]["editable"])

        unlocked = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": snap_before["storyboard"][0]["unlock_token"]},
            headers=self.headers,
        )
        self.assertEqual(unlocked.status_code, 200, unlocked.json)
        self.assertFalse(unlocked.json["can_resume_video"])
        self.assertFalse(unlocked.json["storyboard"][0]["submission_unknown"])
        self.assertTrue(unlocked.json["storyboard"][0]["editable"])
        # Original completed state.json record and image remain untouched
        self.assertEqual(target.read_bytes(), orig)
        self.assertEqual(state_path.read_bytes(), before_state)
        pending = json.loads((self.out / "inputs/frame-edit.json").read_text(encoding="utf-8"))
        self.assertIs(pending["submission_unknown"], False)
        self.assertIsNone(pending["submission_attempt"])
        self.assertTrue(pending["submission_unlocked"])

        with patch.object(self.jobs, "launch") as launch:
            resumed = self.client.post(f"/api/jobs/{self.identifier}/resume", json={}, headers=self.headers)
        self.assertEqual(resumed.status_code, 400, resumed.json)
        launch.assert_not_called()
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        with patch.object(frames, "draw") as draw, self.assertRaises(RuntimeError) as blocked:
            storyboard.regenerate(request)
        self.assertEqual(str(blocked.exception), storyboard.message("frame_submission_unlocked", request["lang"]))
        draw.assert_not_called()
        self.assertEqual(state_path.read_bytes(), before_state)

        # Manual regeneration now succeeds
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            regen = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry edit"}, headers=self.headers)
        self.assertEqual(regen.status_code, 200, regen.json)
        launch.assert_called_once()
        new_pending = json.loads((self.out / "inputs/frame-edit.json").read_text(encoding="utf-8"))
        self.assertNotIn("submission_unlocked", new_pending)

    def test_unlock_rejects_stale_token_after_another_edit_submission_attempt(self):
        state_path = self.out / "state.json"
        pending_path = self.out / "inputs/frame-edit.json"
        film.Job(self.out).put("frames", "s1-1", prompt="Original", error="Previous failure")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        frame_url = f"/api/jobs/{self.identifier}/frames/s1-1"
        tokens = []
        attempts = []
        for attempt in range(2):
            with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
                started = self.client.post(frame_url, json={"prompt": "Same retry prompt"}, headers=self.headers)
            self.assertEqual(started.status_code, 200, started.json)
            with patch.object(frames.config, "apimart_key", return_value="k"), \
                 patch.object(frames.http, "request", side_effect=frames.http.TransportError("SSL EOF")):
                with self.assertRaises(frames.http.TransportError):
                    storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
            self.jobs.find(self.identifier)["status"] = "failed"
            pending = json.loads(pending_path.read_text(encoding="utf-8"))
            attempts.append(pending["submission_attempt"])
            lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
            tokens.append(lock_id)
            self.assertRegex(lock_id, r"^[0-9a-f]{24}$")
            if attempt == 0:
                unlocked = self.client.post(frame_url + "/unlock",
                                            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
                                            headers=self.headers)
                self.assertEqual(unlocked.status_code, 200, unlocked.json)

        self.assertNotEqual(attempts[0], attempts[1])
        self.assertNotEqual(tokens[0], tokens[1])
        before_pending = pending_path.read_bytes()
        before_state = state_path.read_bytes()
        for token_fields in ({}, {"unlock_token": 123}, {"unlock_token": " "}):
            with self.subTest(token_fields=token_fields):
                bad_response = self.client.post(frame_url + "/unlock",
                                                json={"confirmed_not_accepted": True, **token_fields},
                                                headers=self.headers)
                self.assertEqual(bad_response.status_code, 400, bad_response.json)
                self.assertIn("unlock_token", bad_response.json["error"])
                self.assertEqual(pending_path.read_bytes(), before_pending)
                self.assertEqual(state_path.read_bytes(), before_state)
        headers = {**self.headers, "Accept-Language": "en"}
        stale = self.client.post(frame_url + "/unlock",
                                 json={"confirmed_not_accepted": True, "unlock_token": tokens[0]}, headers=headers)
        self.assertEqual(stale.status_code, 400, stale.json)
        self.assertEqual(stale.json["error"], storyboard.message("frame_unlock_stale", "en", frame="s1-1"))
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual(self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"], tokens[1])

    def test_batch_unlock_token_rotates_for_the_same_prompt_and_error(self):
        self.jobs.find(self.identifier)["status"] = "interrupted"
        job = film.Job(self.out)
        job.put("frames", "s1-1", prompt="Same batch prompt", error="SSL EOF")
        output = self.out / "candidate.png"
        tokens = []
        attempts = []
        for _ in range(2):
            with patch.object(frames.config, "apimart_key", return_value="k"), \
                 patch.object(frames.http, "request", side_effect=frames.http.TransportError("SSL EOF")):
                with self.assertRaises(frames.http.TransportError):
                    frames.draw("Same batch prompt", [], "9:16", output,
                                record=lambda **values: job.put("frames", "s1-1", **values))
            lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0].get("unlock_token")
            self.assertRegex(lock_id or "", r"^[0-9a-f]{24}$")
            tokens.append(lock_id)
            attempts.append(job.state["frames"]["s1-1"]["submission_attempt"])
            unlocked = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
                                        json={"confirmed_not_accepted": True, "unlock_token": lock_id},
                                        headers=self.headers)
            self.assertEqual(unlocked.status_code, 200, unlocked.json)
            job = film.Job(self.out)
            self.assertIsNone(job.state["frames"]["s1-1"]["submission_attempt"])

        self.assertNotEqual(attempts[0], attempts[1])
        self.assertNotEqual(tokens[0], tokens[1])

    def test_unlocked_edit_shows_new_error_after_prior_moderation_rejection(self):
        film.Job(self.out).put("frames", "s1-1", prompt="Original", failed_prompt="Rejected prompt",
                               task_failed=True, error="ContentPolicyError: prior rejection",
                               moderation_error="content_policy_violation")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        frame_url = f"/api/jobs/{self.identifier}/frames/s1-1"
        edit = {"prompt": "Edited prompt"}
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            started = self.client.post(frame_url, json=edit, headers=self.headers)
        self.assertEqual(started.status_code, 200, started.json)
        with patch.object(frames.config, "apimart_key", return_value="k"), \
             patch.object(frames.http, "request", side_effect=frames.http.TransportError("SSL EOF")):
            with self.assertRaises(frames.http.TransportError):
                storyboard.regenerate(json.loads(self.request_path.read_text(encoding="utf-8")))
        self.jobs.find(self.identifier)["status"] = "failed"

        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
        unlocked = self.client.post(frame_url + "/unlock",
                                    json={"confirmed_not_accepted": True, "unlock_token": lock_id},
                                    headers=self.headers)
        self.assertEqual(unlocked.status_code, 200, unlocked.json)
        frame = unlocked.json["storyboard"][0]
        self.assertFalse(frame["moderation_failed"])
        self.assertEqual(frame["error"], "SSL EOF")
        self.assertTrue(frame["editable"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            retried = self.client.post(frame_url, json=edit, headers=self.headers)
        self.assertEqual(retried.status_code, 200, retried.json)
        launch.assert_called_once()

    def test_unlock_rejects_interrupted_demo_before_demo_script_exists(self):
        self.jobs.find(self.identifier)["status"] = "interrupted"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            demo = self.client.post("/api/jobs", json={
                "kind": "film", "demo": True, "frames": "shot", "film": self.request["film"],
                "output_dir": str(self.out.parent / "demo-output"),
            }, headers=self.headers)
        self.assertEqual(demo.status_code, 201, demo.json)
        demo_id = demo.json["id"]
        self.jobs.find(demo_id)["status"] = "interrupted"
        self.assertFalse((Path(demo.json["output_dir"]) / "inputs/demo-film.json").exists())
        unlocked = self.client.post(f"/api/jobs/{demo_id}/frames/s1-1/unlock",
                                    json={"confirmed_not_accepted": True, "unlock_token": "demo-token"},
                                    headers=self.headers)
        self.assertEqual(unlocked.status_code, 400, unlocked.json)
        self.assertIn("s1-1", unlocked.json["error"])

    def test_unlock_keeps_both_records_unchanged_when_log_cannot_open(self):
        self.jobs.find(self.identifier)["status"] = "interrupted"
        pending_path = self.out / "inputs/frame-edit.json"
        storyboard.write_json(pending_path, {
            "key": "s1-1", "prompt": "Edited", "revision": "edit-revision", "submission_unknown": True,
        })
        film.Job(self.out).put("frames", "s1-1", prompt="Batch", submission_unknown=True)
        state_path = self.out / "state.json"
        before_pending = pending_path.read_bytes()
        before_state = state_path.read_bytes()
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]
        log_path = self.jobs.storage / "jobs" / f"{self.identifier}.log"
        log_path.mkdir()

        refused = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json["code"], "job_log_unsafe")
        self.assertEqual(pending_path.read_bytes(), before_pending)
        self.assertEqual(state_path.read_bytes(), before_state)

    def test_unlock_frame_rejects_known_task_running_job_and_wrong_key(self):
        self._enable_two_shots()
        self.jobs.find(self.identifier)["status"] = "succeeded"
        film.Job(self.out).put("frames", "s1-1", prompt="p1", task=None, submission_unknown=True, error="SSL EOF")
        film.Job(self.out).put("frames", "s1-2", prompt="p2", submission_unknown=True, task="already-accepted", error="poll lost")
        first, second = self.jobs.snapshot(self.identifier)["storyboard"]
        self.assertIsNone(second["unlock_token"])
        unlock_payload = {"confirmed_not_accepted": True, "unlock_token": first["unlock_token"]}

        # Known task must never be unlocked
        has_task = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-2/unlock",
            json=unlock_payload,
            headers=self.headers,
        )
        self.assertEqual(has_task.status_code, 400)
        self.assertIn("s1-2", has_task.json["error"])
        self.assertEqual(film.Job(self.out).state["frames"]["s1-2"]["task"], "already-accepted")

        # Unknown key returns 404
        missing_key = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s9-9/unlock",
            json=unlock_payload,
            headers=self.headers,
        )
        self.assertEqual(missing_key.status_code, 404)

        # Running job must reject mutation
        self.jobs.find(self.identifier)["status"] = "running"
        while_running = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json=unlock_payload,
            headers=self.headers,
        )
        self.assertEqual(while_running.status_code, 400)
        self.assertNotIn("s1-1", while_running.json["error"])
        self.assertTrue(film.Job(self.out).state["frames"]["s1-1"]["submission_unknown"])

        # Unlocking a non-unknown sibling leaves s1-1 locked
        self.jobs.find(self.identifier)["status"] = "succeeded"
        film.Job(self.out).put("frames", "s1-2", prompt="p2", submission_unknown=False, task=None, error="other")
        wrong_sibling = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-2/unlock",
            json=unlock_payload,
            headers=self.headers,
        )
        self.assertEqual(wrong_sibling.status_code, 400)
        self.assertIn("s1-2", wrong_sibling.json["error"])
        self.assertTrue(film.Job(self.out).state["frames"]["s1-1"]["submission_unknown"])

    # Generated by /ship coverage audit
    # Value: protects=unlock_frame injects fallback error for errorless missing-PNG frame-edit and blocks unlock when frame-edit already has a task; fails_when=pending fallback-error guard or pending task guard is dropped; why_new=existing unlock tests only covered state.json fallback error and state.json known task, not frame-edit.json; seam=none; no_claim=live APIMart task lookup (offline Flask test_client only)
    def test_unlock_pending_frame_edit_fallback_error_and_known_task_guard(self):
        film.Job(self.out).put("frames", "s1-1", prompt="Shot one", error="previous error")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            started = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Retry edit"}, headers=self.headers)
        self.assertEqual(started.status_code, 200, started.json)

        # Pending frame-edit with a known APIMart task ID must never be unlocked
        pending_path = self.out / "inputs" / "frame-edit.json"
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        pending.update(submission_unknown=True, task="known-edit-task", error=None)
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        self.jobs.find(self.identifier)["status"] = "interrupted"
        before_pending = pending_path.read_bytes()
        self.assertIsNone(self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"])

        blocked = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": "known-task-token"},
            headers=self.headers,
        )
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("s1-1", blocked.json["error"])
        self.assertEqual(pending_path.read_bytes(), before_pending)

        # Pending frame-edit with no task, no error, and no PNG gets fallback error on unlock
        pending.update(task=None, error=None, submission_unknown=True)
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        film.Job(self.out).put("frames", "s1-1", prompt="Shot one", error=None, moderation_error=None)
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]

        unlocked = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(unlocked.status_code, 200, unlocked.json)
        saved_pending = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertIs(saved_pending["submission_unknown"], False)
        self.assertTrue(saved_pending.get("error"))
        frame = unlocked.json["storyboard"][0]
        self.assertFalse(frame["submission_unknown"])
        self.assertTrue(frame["error"])
        self.assertTrue(frame["editable"])
        self.assertTrue(frame["references_editable"])
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch") as launch:
            regen = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Manual retry"}, headers=self.headers)
        self.assertEqual(regen.status_code, 200, regen.json)
        launch.assert_called_once()

    # Generated by /ship coverage audit
    # Value: protects=POST /frames/<key>/unlock returns 400 on non-object JSON bodies and non-film jobs instead of 500; fails_when=dict check in server.py or kind!=film guard in jobs.py is removed; why_new=existing unlock tests only sent JSON objects to film jobs; seam=none; no_claim=HTTP reverse proxy or TLS layer (Flask test_client only)
    def test_unlock_frame_rejects_non_object_payload_and_non_film_job(self):
        film.Job(self.out).put("frames", "s1-1", prompt="Shot one", submission_unknown=True, error="SSL EOF")
        self.jobs.find(self.identifier)["status"] = "succeeded"
        before_state = (self.out / "state.json").read_bytes()
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]

        for non_object in ([], True, "confirmed"):
            res = self.client.post(
                f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
                json=non_object,
                headers=self.headers,
            )
            self.assertEqual(res.status_code, 400, non_object)
        self.assertEqual((self.out / "state.json").read_bytes(), before_state)

        missing_job = self.client.post(
            "/api/jobs/nonexistent/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(missing_job.status_code, 404)

        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            created_one = self.client.post(
                "/api/jobs",
                json={
                    "kind": "one",
                    "demo": True,
                    "prompt": "A ball rolls.",
                    "seconds": 5,
                    "aspect": "9:16",
                    "output_dir": str(self.out.parent / "one-output"),
                },
                headers=self.headers,
            )
        self.assertEqual(created_one.status_code, 201, created_one.json)
        one_id = created_one.json["id"]
        self.jobs.find(one_id)["status"] = "succeeded"

        non_film = self.client.post(
            f"/api/jobs/{one_id}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(non_film.status_code, 400, non_film.json)

    def test_unlock_interrupted_pending_edit_with_existing_png_does_not_recharge_on_sibling_resume(self):
        """Regression: interrupted errorless frame-edit over an existing PNG must still get
        a fallback error on unlock so sibling resume switches to operation='frames' instead
        of re-submitting a paid edit for this frame."""
        self._enable_two_shots()
        target = self.out / "frames" / "s1-1.png"
        orig_bytes = target.read_bytes()
        film.Job(self.out).put("frames", "s1-1", prompt="Original", file=str(target), cny=0.2, task="done-old-task")
        (self.out / "frames" / "s1-2.png").unlink()
        film.Job(self.out).put("frames", "s1-2", prompt="Shot two", file=None, task="inflight-s1-2")
        self.jobs.find(self.identifier)["status"] = "succeeded"

        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch"):
            started = self.client.post(f"/api/jobs/{self.identifier}/frames/s1-1", json={"prompt": "Edited shot one"}, headers=self.headers)
        self.assertEqual(started.status_code, 200, started.json)

        # Simulate worker SIGKILL right after before_submit marked submission_unknown=True (no error written)
        pending_path = self.out / "inputs" / "frame-edit.json"
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        pending.update(submission_unknown=True, task=None, error=None, downloaded=False)
        pending_path.write_text(json.dumps(pending), encoding="utf-8")
        self.jobs.find(self.identifier)["status"] = "interrupted"
        lock_id = self.jobs.snapshot(self.identifier)["storyboard"][0]["unlock_token"]

        unlocked = self.client.post(
            f"/api/jobs/{self.identifier}/frames/s1-1/unlock",
            json={"confirmed_not_accepted": True, "unlock_token": lock_id},
            headers=self.headers,
        )
        self.assertEqual(unlocked.status_code, 200, unlocked.json)
        saved_pending = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertIs(saved_pending["submission_unknown"], False)
        self.assertTrue(saved_pending.get("error"), "Unlocked interrupted pending edit must record fallback error even when an old PNG exists")
        self.assertTrue(unlocked.json["can_resume_frames"], "In-flight sibling s1-2 must stay resumable via frames batch, not re-running frame edit")
        self.assertTrue(unlocked.json["storyboard"][0]["editable"])
        self.assertTrue(unlocked.json["storyboard"][1]["task_pending"])
        self.assertEqual(unlocked.json["recovery_action"], "retrieve_only")
        film.Job(self.out).put("frames", "s1-2", error="Polling interrupted")
        snapshot = self.jobs.snapshot(self.identifier)
        self.assertTrue(snapshot["storyboard"][1]["task_pending"])
        self.assertTrue(snapshot["can_resume_frames"])

        captured = {}
        def fake_launch(record, request, env):
            captured["operation"] = request["operation"]
            captured["resume_frame_tasks"] = request.get("resume_frame_tasks")
        with patch("workbench.jobs.preflight"), patch.object(self.jobs, "launch", side_effect=fake_launch):
            resumed = self.client.post(f"/api/jobs/{self.identifier}/resume", headers=self.headers)
        self.assertEqual(resumed.status_code, 200, resumed.json)
        self.assertEqual(captured.get("operation"), "frames", "Resume must poll sibling s1-2 in batch frames mode instead of re-charging s1-1")
        self.assertTrue(captured.get("resume_frame_tasks"))
        self.assertFalse(pending_path.exists(), "Resuming sibling frames must drop the dead unsubmitted frame-edit.json")
        with patch.object(frames, "submit", side_effect=AssertionError("unexpected frame submission")) as submit, \
             patch.object(frames, "poll", return_value={"state": "done", "url": "fake://image", "cny": 0.1}) as poll, \
             patch.object(frames.http, "download", side_effect=lambda url, path: Image.new("RGB", (8, 8)).save(path)):
            storyboard.run(json.loads(self.request_path.read_text(encoding="utf-8")))
        submit.assert_not_called()
        poll.assert_called_once_with("inflight-s1-2")
        self.assertEqual(target.read_bytes(), orig_bytes)
        self.assertEqual(film.Job(self.out).state["frames"]["s1-1"]["task"], "done-old-task")
