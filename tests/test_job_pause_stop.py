"""Tests for Stage 1A/1B/1C cooperative pause/stop engine, management APIs, and downgrade safety."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from h3ref import comfy, config, film, frames, http, media, rewrite, rh
from workbench import demo, segments, storyboard


def _write_control(job_dir: Path, action: str, operation_id: str) -> Path:
    path = job_dir / "inputs" / "control.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"action": action, "requested_at": time.time(), "operation_id": operation_id}),
        encoding="utf-8",
    )
    return path


def _sample_film(base: Path, *, shots: int = 3) -> dict:
    board = base / "board.png"
    cast_img = base / "hero.png"
    from PIL import Image
    for p in (board, cast_img):
        if not p.exists():
            Image.new("RGB", (64, 64), "#103c3c").save(p)
    shot_list = []
    t = 0.0
    for idx in range(shots):
        shot_list.append({
            "start": t,
            "end": t + 4.0,
            "camera": "中景",
            "action": f"小林第 {idx + 1} 镜动作",
            "line": "",
        })
        t += 4.0
    return {
        "title": "暂停测试短片",
        "aspect": "9:16",
        "look": "写实电影质感",
        "setting": "室内书房",
        "board": str(board),
        "cast": [{"name": "小林", "look": "黑发白衬衫", "picture": str(cast_img)}],
        "shots": shot_list,
    }


class FrameTaskPendingRegressionTest(unittest.TestCase):
    """CEO-H1: errorless in-flight APIMart task_id after hard stop must remain task_pending."""

    def test_task_pending_true_for_errorless_task_without_file(self):
        self.assertTrue(frames.task_pending({"task": "apimart-123"}))
        self.assertTrue(frames.task_pending({"task": "apimart-123", "error": None, "file": None}))

    def test_task_pending_false_when_completed_or_terminal(self):
        self.assertFalse(frames.task_pending({"task": "apimart-123", "file": "/tmp/s1-1.png", "error": None}))
        self.assertFalse(frames.task_pending({"task": "apimart-123", "task_failed": True, "error": "boom"}))
        self.assertFalse(frames.task_pending({"task": "apimart-123", "moderation_error": "policy", "error": "mod"}))
        self.assertFalse(frames.task_pending({"task": None, "error": "boom"}))

    def test_task_pending_true_when_error_and_not_terminal_even_with_previous_file(self):
        self.assertTrue(frames.task_pending({"task": "apimart-123", "file": "/tmp/old.png", "error": "poll timeout"}))


class ControlModuleTest(unittest.TestCase):
    """DX-H1 / CEO-H2: run-scoped control.json, CLI zero-break, corrupt JSON degrade, exit-75 diagnostic."""

    def test_control_scoping_and_cli_isolation(self):
        from h3ref import control

        self.assertEqual(control.EXIT_CODE_PAUSED, 75)
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            _write_control(job_dir, "pause", "op-123")

            # Direct CLI without H3_WORKBENCH_WORKER=1 ignores leftover control.json.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("H3_WORKBENCH_WORKER", None)
                os.environ.pop("H3_WORKBENCH_OPERATION_ID", None)
                self.assertFalse(control.should_pause(job_dir))

            # Mismatched operation_id is ignored.
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-other"}):
                self.assertFalse(control.should_pause(job_dir))

            # Matching worker + operation_id honors pause & stop.
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-123"}):
                self.assertTrue(control.should_pause(job_dir))
                with self.assertRaises(control.JobPaused):
                    control.check_pause(job_dir)

            _write_control(job_dir, "stop", "op-123")
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-123"}):
                self.assertTrue(control.should_pause(job_dir))

    def test_corrupt_control_json_degrades_safely_with_stderr_warning(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            ctrl = job_dir / "inputs" / "control.json"
            ctrl.parent.mkdir(parents=True, exist_ok=True)
            ctrl.write_text("{corrupt-json", encoding="utf-8")
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-1"}):
                with mock.patch("sys.stderr", stderr):
                    self.assertFalse(control.should_pause(job_dir))
            self.assertIn("control.json", stderr.getvalue())
            self.assertIn("JSONDecodeError", stderr.getvalue())

    def test_transient_permission_error_retries_three_times(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            _write_control(job_dir, "pause", "op-retry")
            real_read = Path.read_text
            calls = {"n": 0}

            def flaky_read(self_path, *args, **kwargs):
                if self_path.name == "control.json":
                    calls["n"] += 1
                    if calls["n"] < 3:
                        raise PermissionError("locked by writer")
                return real_read(self_path, *args, **kwargs)

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-retry"}):
                with mock.patch.object(Path, "read_text", flaky_read), mock.patch.object(control.time, "sleep"):
                    self.assertTrue(control.should_pause(job_dir))
            self.assertEqual(calls["n"], 3)

    def test_emit_paused_diagnostic_writes_only_to_stderr(self):
        from h3ref import control

        stdout = io.StringIO()
        stderr = io.StringIO()
        exc = control.JobPaused(control_path=Path("/tmp/job/inputs/control.json"), operation_id="op-99")
        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            control.emit_paused_diagnostic(exc, job_dir=Path("/tmp/job"), lang="en")
        self.assertEqual(stdout.getvalue(), "")
        err_text = stderr.getvalue()
        self.assertIn("JOB_PAUSED", err_text)
        self.assertIn("op-99", err_text)
        self.assertIn("side_effects=partial", err_text)
        self.assertIn("docs/workbench.md#job-control-errors", err_text)


class WorkerAdmissionPauseTest(unittest.TestCase):
    """ENG-H1 / ENG2-H2: pre-POST admission checks, retry interrupts, error precedence, drain_only."""

    def test_frames_draw_post_upload_pause_writes_no_submission_unknown_and_zero_posts(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ref_img = base / "ref.png"
            from PIL import Image
            Image.new("RGB", (32, 32), "#ffffff").save(ref_img)
            out_img = base / "out.png"
            paused = {"flag": False}
            recorded = []

            def fake_upload(path):
                paused["flag"] = True  # Pause arrives right after upload finishes.
                return "https://example.invalid/ref.jpg"

            with mock.patch.object(frames, "_upload", side_effect=fake_upload), \
                 mock.patch.object(frames.config, "apimart_key", return_value="test-apimart-key"), \
                 mock.patch.object(frames.http, "request", side_effect=AssertionError("must not POST generation")):
                with self.assertRaises(control.JobPaused):
                    frames.draw(
                        "prompt", [ref_img], "9:16", out_img,
                        record=lambda **kw: recorded.append(kw),
                        should_pause=lambda: paused["flag"],
                    )
            self.assertEqual(recorded, [])

    def test_describe_composition_and_rewrite_stop_between_retries_on_pause(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            script = _sample_film(Path(tmp), shots=1)
            comp_calls = {"n": 0}
            comp_paused = {"flag": False}

            def fake_infer(_msgs):
                comp_calls["n"] += 1
                comp_paused["flag"] = True
                return {"choices": [{"message": {"content": "not json"}}]}

            with self.assertRaises(control.JobPaused):
                frames.describe_composition(
                    script, script["shots"][0], max_retries=3, infer=fake_infer,
                    should_pause=lambda: comp_paused["flag"],
                )
            self.assertEqual(comp_calls["n"], 1)

            # Inner _llm HTTP retry backoff checks pause before next POST.
            llm_calls = {"n": 0}
            llm_paused = {"flag": False}

            def fake_urlopen(req, timeout=None):
                llm_calls["n"] += 1
                llm_paused["flag"] = True
                raise http.urllib.error.URLError("transient")

            with mock.patch.object(http, "_open_fn", return_value=fake_urlopen), \
                 mock.patch.object(config, "llm_key", return_value="llm-key"), \
                 mock.patch.object(http.time, "sleep"):
                with self.assertRaises(control.JobPaused):
                    rewrite._llm("hello", tries=3, should_pause=lambda: llm_paused["flag"])
            self.assertEqual(llm_calls["n"], 1)

    def test_rh_submit_with_retry_interrupts_60s_backoff_on_pause(self):
        from h3ref import control

        calls = {"submit": 0, "sleeps": []}
        paused = {"flag": False}
        recorded = []

        def fake_submit(_g):
            calls["submit"] += 1
            raise rh.QueueFull("421 queue full", code=421)

        def fake_sleep(sec):
            calls["sleeps"].append(sec)
            if len(calls["sleeps"]) >= 2:
                paused["flag"] = True

        with mock.patch.object(rh, "submit", side_effect=fake_submit), \
             mock.patch.object(rh.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(control.JobPaused):
                rh.submit_with_retry(
                    {"1": {}}, log=lambda _m: None,
                    record_submission=recorded.append,
                    should_pause=lambda: paused["flag"],
                )
        self.assertEqual(calls["submit"], 1)
        self.assertEqual(recorded, [True, False])
        self.assertLessEqual(len(calls["sleeps"]), 2)
        self.assertTrue(all(s <= 1.0 for s in calls["sleeps"]))

    def test_comfy_submit_and_pool_acquire_check_pause_without_marking_unhealthy(self):
        from h3ref import control

        recorded = []
        with mock.patch.object(comfy, "submit", side_effect=AssertionError("must not POST")):
            with self.assertRaises(control.JobPaused):
                comfy.submit_with_retry(
                    {"1": {}}, log=lambda _m: None,
                    record_submission=recorded.append,
                    should_pause=lambda: True,
                )
        self.assertEqual(recorded, [])

        pool = comfy.ComfyNodePool(["http://127.0.0.1:8188"])
        held = pool.acquire()
        paused = {"flag": False}

        def trigger():
            time.sleep(0.05)
            paused["flag"] = True

        t = threading.Thread(target=trigger, daemon=True)
        t.start()
        t0 = time.monotonic()
        with self.assertRaises(control.JobPaused):
            pool.acquire(should_pause=lambda: paused["flag"])
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual(pool.healthy_count(), 1)
        pool.release(held)

    def test_stage_frames_drains_preexisting_task_first_and_keeps_post_upload_pause_clean(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=3)
            job_dir = base / "job"
            job = film.Job(job_dir)
            segs = film.plan(script["shots"])
            pics = {s["idx"]: film.refs(script, s, "shot") for s in segs}
            # Shot 3 already has an accepted remote task from a prior run.
            job.put("frames", "s1-3", task="pre-task-3", prompt="saved prompt 3")

            drawn_tasks = []
            paused = {"flag": False}

            def fake_draw(text, refs, aspect, out, record=lambda **k: None, task=None, *, settle=None, should_pause=None):
                drawn_tasks.append((out.stem, task))
                if task == "pre-task-3":
                    out.write_bytes(b"png-3")
                    return 0.1
                # Shot 1 simulates post-upload pause before generation POST.
                paused["flag"] = True
                raise control.JobPaused()

            with mock.patch.object(frames, "draw", side_effect=fake_draw):
                with self.assertRaises(control.JobPaused):
                    film.stage_frames(
                        job, script, segs, pics,
                        resume_tasks=True,
                        optimize_storyboard=False,
                        should_pause=lambda: paused["flag"],
                    )

            # Pass 1 drained s1-3 first; s1-1 raised JobPaused without recording error; s1-2 was not admitted.
            self.assertEqual(drawn_tasks[0], ("s1-3", "pre-task-3"))
            self.assertTrue((job_dir / "frames" / "s1-3.png").is_file())
            self.assertNotIn("error", job.state["frames"].get("s1-1", {}))
            self.assertNotIn("s1-2", [k for k, _ in drawn_tasks])
            self.assertNotIn("frame_failures", job.state)

    def test_stage_prompts_real_error_beats_pause_and_cancels_cleanly(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 2 segments (16s each? make 4 shots of 6s = 2 segments)
            script = _sample_film(base, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            job_dir = base / "job"
            job = film.Job(job_dir)
            segs = film.plan(script["shots"])
            self.assertGreaterEqual(len(segs), 2)
            pics = {s["idx"]: film.refs(script, s, "none") for s in segs}

            def fake_rewrite(zh, n_images, seconds, aspect, **kw):
                if "第 1 镜" in zh:
                    raise control.JobPaused()
                raise rewrite.RewriteFatalError("auth 401")

            with mock.patch.object(rewrite, "rewrite", side_effect=fake_rewrite):
                with self.assertRaises(rewrite.RewriteFatalError):
                    film.stage_prompts(job, script, segs, pics, should_pause=lambda: False)

    def test_stage_generate_comfy_failover_pause_and_cancelled_error_precedence(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            job_dir = base / "job"
            job = film.Job(job_dir)
            segs = film.plan(script["shots"])
            pics = {s["idx"]: film.refs(script, s, "shot") for s in segs}
            (job_dir / "frames").mkdir(parents=True, exist_ok=True)
            for s in segs:
                job.put("segs", str(s["idx"]), h3="subject_definitions:\nA\n\nsummary:\nS\n\nretention_analysis:\nR\n\ndetailed_description:\n[Shot 1] X\n\noverall_soundscape:\nO\n\nnon_diegetic_music:\nN/A")
                for p in pics[s["idx"]]:
                    if p["kind"] == "frame":
                        (job_dir / "frames" / f"s{s['idx'] + 1}-{p['shot'] + 1}.png").write_bytes(b"png")

            # Seg 1 already in flight; seg 2 unsubmitted -> pause must let seg 1 finish and raise JobPaused (not CancelledError).
            job.put("segs", "0", task="inflight-1", provider="runninghub", submitted=time.time())
            submitted = []
            paused = {"flag": True}

            def fake_poll(task):
                return {"state": "done", "url": "offline://clip", "cny": 0.1, "run_seconds": 5.0}

            with mock.patch.object(rh, "upload", side_effect=lambda p: submitted.append(p) or "u"), \
                 mock.patch.object(rh, "submit_with_retry", side_effect=AssertionError("must not submit new seg")), \
                 mock.patch.object(rh, "poll", side_effect=fake_poll), \
                 mock.patch.object(film.http, "download", side_effect=lambda url, path: path.write_bytes(b"mp4")), \
                 mock.patch.object(media, "last_frame", side_effect=lambda vid, out: out.write_bytes(b"jpg")), \
                 mock.patch.object(config, "video_settings", return_value={"provider": "runninghub", "concurrency": 2, "comfyui_urls": []}):
                with self.assertRaises(control.JobPaused):
                    film.stage_generate(job, script, segs, pics, "shot", should_pause=lambda: paused["flag"])
            self.assertEqual(submitted, [])
            self.assertTrue((job_dir / "clips" / "seg1.mp4").is_file())
            self.assertEqual(job.state["segs"]["0"]["cny"], 0.1)

    def test_stage_generate_comfy_upload_pause_preserves_node_health(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=1)
            job = film.Job(base / "job")
            segs = film.plan(script["shots"])
            pics = {0: film.refs(script, segs[0], "none")}
            job.put("segs", "0", h3="h3")
            pool = comfy.ComfyNodePool(["http://127.0.0.1:8188", "http://127.0.0.1:8189"])

            with mock.patch.object(config, "video_settings", return_value={
                "provider": "comfyui", "comfyui_urls": ["http://127.0.0.1:8188", "http://127.0.0.1:8189"],
                "comfyui_url": "http://127.0.0.1:8188", "comfyui_api_key": "", "concurrency": 2,
            }), mock.patch.object(comfy, "upload_many", side_effect=control.JobPaused()):
                with self.assertRaises(control.JobPaused):
                    film.gen_segment(job, script, segs[0], pics[0], node_pool=pool, should_pause=lambda: False)
            self.assertEqual(pool.healthy_count(), 2)
            # Verify lease was released cleanly.
            a = pool.acquire()
            b = pool.acquire()
            self.assertNotEqual(a, b)

    def test_storyboard_and_segments_pause_preserve_pending_and_allow_accepted_tasks(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out = base / "job"
            (out / "inputs").mkdir(parents=True, exist_ok=True)
            script = _sample_film(base, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "frame", "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            pending_frame = {
                "key": "s1-1", "prompt": "edited prompt", "revision": "rev1",
                "previous": {}, "task": None, "applied": False,
            }
            (out / "inputs" / "frame-edit.json").write_text(json.dumps(pending_frame), encoding="utf-8")
            _write_control(out, "pause", "op-frame")

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-frame"}), \
                 mock.patch.object(frames, "draw", side_effect=AssertionError("must not draw")):
                with self.assertRaises(control.JobPaused):
                    storyboard.regenerate(req)
            saved_pending = json.loads((out / "inputs" / "frame-edit.json").read_text(encoding="utf-8"))
            self.assertFalse(saved_pending.get("applied"))
            self.assertIsNone(saved_pending.get("error"))

            # Already accepted task_id ignores pause and finishes download/publication.
            saved_pending["task"] = "accepted-frame-task"
            (out / "inputs" / "frame-edit.json").write_text(json.dumps(saved_pending), encoding="utf-8")
            def fake_draw_resume(prompt, refs, aspect, target, record=lambda **k: None, task=None, **kw):
                target.write_bytes(b"new-frame")
                return 0.25

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-frame"}), \
                 mock.patch.object(frames, "poll", return_value={"state": "done", "url": "offline://f", "cny": 0.25}), \
                 mock.patch.object(frames, "draw", side_effect=fake_draw_resume):
                storyboard.regenerate(req)
            self.assertTrue((out / "frames" / "s1-1.png").is_file())
            self.assertTrue(json.loads((out / "inputs" / "frame-edit.json").read_text(encoding="utf-8"))["applied"])

    def test_demo_atomic_staging_and_pause_checkpoint(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out = base / "demo-job"
            (out / "inputs").mkdir(parents=True, exist_ok=True)
            script = _sample_film(base, shots=2)
            req = {
                "kind": "film", "demo": True, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "frames", "film": script,
            }
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            _write_control(out, "pause", "op-demo")

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-demo"}):
                with self.assertRaises(control.JobPaused):
                    demo.run(req)
            # Zero frames drawn and zero dot-files leaked into frames/clips.
            self.assertEqual(list((out / "frames").glob("*")) if (out / "frames").exists() else [], [])

            # When not paused, staging dir uses private inputs/.staging and no dot-files remain in frames/.
            (out / "inputs" / "control.json").unlink()
            demo.run(req)
            frame_files = sorted(p.name for p in (out / "frames").glob("*"))
            self.assertEqual(frame_files, ["s1-1.png", "s1-2.png"])

    def test_segments_regenerate_pause_and_accepted_staged_drain(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out = base / "job"
            (out / "inputs").mkdir(parents=True, exist_ok=True)
            (out / "clips").mkdir(parents=True, exist_ok=True)
            (out / "frames").mkdir(parents=True, exist_ok=True)
            script = _sample_film(base, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "frames" / "s1-1.png").write_bytes(b"png")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "segment", "segment": 1,
                "segment_revision": "rev-seg", "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            pending_seg = {
                "number": 1, "revision": "rev-seg", "version": None, "prompt": "new zh",
                "prompt_format": "source", "source_version": "sv1", "reference_version": "rv1",
                "previous": {}, "applied": False, "generated": False,
            }
            (out / "inputs" / "segment-edit.json").write_text(json.dumps(pending_seg), encoding="utf-8")
            _write_control(out, "pause", "op-seg")

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-seg"}):
                with self.assertRaises(control.JobPaused):
                    segments.regenerate(req)
            after_pause = json.loads((out / "inputs" / "segment-edit.json").read_text(encoding="utf-8"))
            self.assertIsNone(after_pause.get("attempt_error"))

            # Pre-existing accepted staged task drains & publishes even when paused.
            staged_dir = out / "inputs" / "segment-rev-seg"
            staged_job = film.Job(staged_dir)
            staged_job.put("segs", "0", h3="subject_definitions:\nA\n\nsummary:\nS\n\nretention_analysis:\nR\n\ndetailed_description:\n[Shot 1] X\n\noverall_soundscape:\nO\n\nnon_diegetic_music:\nN/A",
                           task="accepted-staged-task", provider="runninghub", submitted=time.time())
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-seg"}), \
                 mock.patch.object(rh, "submit_with_retry", side_effect=AssertionError("must not resubmit")), \
                 mock.patch.object(rh, "poll", return_value={"state": "done", "url": "offline://clip", "cny": 0.2, "run_seconds": 6.0}), \
                 mock.patch.object(film.http, "download", side_effect=lambda u, p: p.write_bytes(b"mp4data")), \
                 mock.patch.object(media, "last_frame", side_effect=lambda v, o: o.write_bytes(b"jpgdata")), \
                 mock.patch.object(media, "duration", return_value=4.0), \
                 mock.patch.object(config, "SUBTITLE_CHECKS_ENABLED", False):
                segments.regenerate(req)
            self.assertTrue((out / "clips" / "seg1.mp4").is_file())
            self.assertTrue(json.loads((out / "inputs" / "segment-edit.json").read_text(encoding="utf-8"))["applied"])

    def test_stage_generate_real_sibling_error_beats_job_paused_and_drain_only(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            job_dir = base / "job"
            job = film.Job(job_dir)
            segs = film.plan(script["shots"])
            pics = {s["idx"]: film.refs(script, s, "shot") for s in segs}
            (job_dir / "frames").mkdir(parents=True, exist_ok=True)
            for s in segs:
                job.put("segs", str(s["idx"]), h3="h3")
                for p in pics[s["idx"]]:
                    if p["kind"] == "frame":
                        (job_dir / "frames" / f"s{s['idx'] + 1}-{p['shot'] + 1}.png").write_bytes(b"png")
            job.put("segs", "0", task="inflight-boom", provider="runninghub", submitted=time.time())

            with mock.patch.object(rh, "poll", side_effect=RuntimeError("remote poll boom")), \
                 mock.patch.object(rh, "submit_with_retry", side_effect=AssertionError("must not submit seg 2")), \
                 mock.patch.object(config, "video_settings", return_value={"provider": "runninghub", "concurrency": 2, "comfyui_urls": []}):
                with self.assertRaisesRegex(RuntimeError, "remote poll boom"):
                    film.stage_generate(job, script, segs, pics, "shot", should_pause=lambda: True)

    def test_film_run_paused_boundary_drains_accepted_video_task(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            job_dir = base / "job"
            (job_dir / "inputs").mkdir(parents=True, exist_ok=True)
            (job_dir / "frames").mkdir(parents=True, exist_ok=True)
            film_path = job_dir / "inputs" / "film.json"
            film_path.write_text(json.dumps(script), encoding="utf-8")
            job = film.Job(job_dir)
            segs = film.plan(script["shots"])
            pics = {s["idx"]: film.refs(script, s, "shot") for s in segs}
            for s in segs:
                for p in pics[s["idx"]]:
                    if p["kind"] == "frame":
                        key = f"s{s['idx'] + 1}-{p['shot'] + 1}"
                        fp = job_dir / "frames" / f"{key}.png"
                        fp.write_bytes(b"png")
                        job.put("frames", key, file=str(fp), cny=0.1)
            job.put("segs", "0", task="accepted-seg1", provider="runninghub", submitted=time.time())

            with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "offline://c", "cny": 0.15, "run_seconds": 4.0}), \
                 mock.patch.object(rh, "submit_with_retry", side_effect=AssertionError("must not submit seg2")), \
                 mock.patch.object(rewrite, "rewrite", side_effect=AssertionError("must not rewrite when paused")), \
                 mock.patch.object(film.http, "download", side_effect=lambda u, p: p.write_bytes(b"mp4")), \
                 mock.patch.object(media, "last_frame", side_effect=lambda v, o: o.write_bytes(b"jpg")), \
                 mock.patch.object(config, "video_settings", return_value={"provider": "runninghub", "concurrency": 2, "comfyui_urls": []}):
                with self.assertRaises(control.JobPaused):
                    film.run(job_dir, film_path, "shot", should_pause=lambda: True)
            self.assertTrue((job_dir / "clips" / "seg1.mp4").is_file())
            self.assertFalse((job_dir / "clips" / "seg2.mp4").exists())

    @unittest.skipIf(os.name == "nt", "POSIX flock check")
    def test_cmd_one_posix_worker_lock_blocks_concurrent_cli(self):
        import fcntl
        import importlib.util

        spec = importlib.util.spec_from_file_location("h3ref_cli_entry", ROOT / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "one-job"
            (out / "inputs").mkdir(parents=True, exist_ok=True)
            lock_path = out / "inputs" / "worker.lock"
            with lock_path.open("a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    args = mock.MagicMock(out=str(out), prompt="", image=[], seconds=5, aspect="9:16", seed=None, check=False)
                    with mock.patch.dict(os.environ, {}, clear=False):
                        os.environ.pop("H3_WORKBENCH_WORKER", None)
                        with self.assertRaises(RuntimeError):
                            cli.cmd_one(args)
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


if __name__ == "__main__":
    unittest.main()
