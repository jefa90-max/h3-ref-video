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
            real_open = os.open
            calls = {"n": 0}

            def flaky_open(path_str, *args, **kwargs):
                if Path(path_str).name == "control.json":
                    calls["n"] += 1
                    if calls["n"] < 3:
                        raise PermissionError("locked by writer")
                return real_open(path_str, *args, **kwargs)

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-retry"}):
                with mock.patch("h3ref.control.os.open", side_effect=flaky_open), mock.patch.object(control.time, "sleep"):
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

            barrier = threading.Barrier(2)

            def fake_rewrite(zh, n_images, seconds, aspect, **kw):
                barrier.wait(timeout=5)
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

    # Value: protects=comfy.upload_many thread-pool admission_scope propagation and http.upload pause/5xx-backoff interruption; fails_when=ContextVar pause checker is dropped across ThreadPoolExecutor workers or http.upload swallows JobPaused / sleeps uninterruptibly on 5xx retry; why_new=existing pause tests mock comfy.upload_many and never execute http.upload under admission_scope; seam=none; no_claim=live ComfyUI multipart upload over network (mocked http._open_fn; unit only)
    def test_comfy_upload_many_and_http_upload_honor_admission_scope_pause(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            img_a = base / "a.png"
            img_b = base / "b.png"
            img_a.write_bytes(b"\x89PNG-A-CONTENT")
            img_b.write_bytes(b"\x89PNG-B-DIFFERENT")

            # 1. Multi-file upload_many uses ThreadPoolExecutor and must copy admission_scope into worker threads.
            with mock.patch.dict(comfy._UPLOADED_CACHE, {}, clear=True), \
                 mock.patch.object(http, "_open_fn", side_effect=AssertionError("must not open HTTP upload while paused")):
                with control.admission_scope(lambda: True):
                    with self.assertRaises(control.JobPaused):
                        comfy.upload_many([img_a, img_b], max_workers=2, base_url="http://127.0.0.1:8188")

            # 2. http.upload interrupts 503 retry backoff via sleep_interruptible and never swallows JobPaused.
            attempts = {"n": 0}
            sleeps = []
            paused = {"flag": False}

            def fake_open(req, timeout=None):
                attempts["n"] += 1
                raise http.urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable", hdrs=None, fp=io.BytesIO(b"busy")
                )

            def fake_sleep(sec):
                sleeps.append(sec)
                if len(sleeps) >= 2:
                    paused["flag"] = True

            with mock.patch.object(http, "_open_fn", return_value=fake_open), \
                 mock.patch.object(http.time, "sleep", side_effect=fake_sleep):
                with control.admission_scope(lambda: paused["flag"]):
                    with self.assertRaises(control.JobPaused):
                        http.upload("http://127.0.0.1:8188/upload/image", "", img_a)
            self.assertEqual(attempts["n"], 1)
            self.assertLessEqual(len(sleeps), 2)
            self.assertTrue(all(s <= 1.0 for s in sleeps))

    # Value: protects=film.stage_generate blocker/chained drain_only & pause paths and film.run redo preservation under drain_only; fails_when=drain_only fails on sibling submission_unknown blocker, submits chained seg 2 while paused/draining, or invalidates paid clips via redo during drain_only; why_new=all existing stage_generate pause tests use unchained mode=shot with no blocker and no redo; seam=none; no_claim=live RunningHub video polling/download (mocked rh.poll and http.download; unit only)
    def test_stage_generate_blocker_chained_drain_only_and_film_run_redo_preservation(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            segs = film.plan(script["shots"])
            self.assertGreaterEqual(len(segs), 2)
            h3_valid = (
                "subject_definitions:\nA\n\nsummary:\nS\n\nretention_analysis:\nR\n\n"
                "detailed_description:\n[Shot 1] X\n\noverall_soundscape:\nO\n\nnon_diegetic_music:\nN/A"
            )

            # 1. Preexisting blocker branch (seg 0 in-flight, seg 1 submission_unknown) with drain_only=True
            #    must drain seg 0 and raise JobPaused instead of raising RuntimeError on seg 1 blocker.
            blk_dir = base / "blocker-job"
            blk_job = film.Job(blk_dir)
            blk_pics = {s["idx"]: film.refs(script, s, "shot") for s in segs}
            (blk_dir / "frames").mkdir(parents=True, exist_ok=True)
            for s in segs:
                blk_job.put("segs", str(s["idx"]), h3=h3_valid)
                for p in blk_pics[s["idx"]]:
                    if p["kind"] == "frame":
                        (blk_dir / "frames" / f"s{s['idx'] + 1}-{p['shot'] + 1}.png").write_bytes(b"png")
            blk_job.put("segs", "0", task="inflight-blk-0", provider="runninghub", submitted=time.time())
            blk_job.put("segs", "1", submission_unknown=True, provider="runninghub")

            with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "offline://c", "cny": 0.12, "run_seconds": 4.0}), \
                 mock.patch.object(rh, "submit_with_retry", side_effect=AssertionError("must not submit blocker")), \
                 mock.patch.object(film.http, "download", side_effect=lambda u, p: p.write_bytes(b"mp4-0")), \
                 mock.patch.object(media, "last_frame", side_effect=lambda v, o: o.write_bytes(b"jpg-0")), \
                 mock.patch.object(config, "video_settings", return_value={"provider": "runninghub", "concurrency": 2, "comfyui_urls": []}):
                with self.assertRaises(control.JobPaused):
                    film.stage_generate(blk_job, script, segs, blk_pics, "shot", drain_only=True)
            self.assertTrue((blk_dir / "clips" / "seg1.mp4").is_file())
            self.assertEqual(blk_job.state["segs"]["0"]["cny"], 0.12)
            self.assertTrue(blk_job.state["segs"]["1"].get("submission_unknown"))

            # 2. Chained mode ("first", prev frame dependency) drains in-flight seg 0 and stops before seg 1
            #    under both drain_only=True and should_pause=lambda: True.
            for case_name, kwargs in (("drain_only", {"drain_only": True}), ("paused", {"should_pause": lambda: True})):
                with self.subTest(chained_case=case_name):
                    ch_dir = base / f"chained-{case_name}"
                    ch_job = film.Job(ch_dir)
                    ch_pics = {s["idx"]: film.refs(script, s, "first") for s in segs}
                    self.assertTrue(any(p["kind"] == "prev" for ps in ch_pics.values() for p in ps))
                    (ch_dir / "frames").mkdir(parents=True, exist_ok=True)
                    for s in segs:
                        ch_job.put("segs", str(s["idx"]), h3=h3_valid)
                        for p in ch_pics[s["idx"]]:
                            if p["kind"] == "frame":
                                (ch_dir / "frames" / f"s{s['idx'] + 1}-{p['shot'] + 1}.png").write_bytes(b"png")
                    ch_job.put("segs", "0", task=f"chain-{case_name}", provider="runninghub", submitted=time.time())
                    with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "offline://c", "cny": 0.14, "run_seconds": 5.0}), \
                         mock.patch.object(rh, "submit_with_retry", side_effect=AssertionError("must not submit chained seg 2")), \
                         mock.patch.object(film.http, "download", side_effect=lambda u, p: p.write_bytes(b"mp4-ch")), \
                         mock.patch.object(media, "last_frame", side_effect=lambda v, o: o.write_bytes(b"jpg-ch")), \
                         mock.patch.object(config, "video_settings", return_value={"provider": "runninghub", "concurrency": 2, "comfyui_urls": []}):
                        with self.assertRaises(control.JobPaused):
                            film.stage_generate(ch_job, script, segs, ch_pics, "first", **kwargs)
                    self.assertTrue((ch_dir / "clips" / "seg1.mp4").is_file())
                    self.assertFalse((ch_dir / "clips" / "seg2.mp4").exists())

            # 3. film.run(..., redo=[1], drain_only=True) must NOT run invalidate_segments or wipe paid seg 1.
            redo_dir = base / "redo-drain"
            (redo_dir / "inputs").mkdir(parents=True)
            (redo_dir / "frames").mkdir(parents=True)
            (redo_dir / "clips").mkdir(parents=True)
            film_path = redo_dir / "inputs" / "film.json"
            film_path.write_text(json.dumps(script), encoding="utf-8")
            redo_job = film.Job(redo_dir)
            redo_pics = {s["idx"]: film.refs(script, s, "shot") for s in segs}
            for s in segs:
                for p in redo_pics[s["idx"]]:
                    if p["kind"] == "frame":
                        key = f"s{s['idx'] + 1}-{p['shot'] + 1}"
                        fp = redo_dir / "frames" / f"{key}.png"
                        fp.write_bytes(b"png")
                        redo_job.put("frames", key, file=str(fp), cny=0.1)
            seg1_clip = redo_dir / "clips" / "seg1.mp4"
            seg1_clip.write_bytes(b"paid-clip-1")
            redo_job.put("segs", "0", file=str(seg1_clip), cny=0.25, h3=h3_valid)

            with mock.patch.object(film, "invalidate_segments", side_effect=AssertionError("must not invalidate on drain_only")):
                with self.assertRaises(control.JobPaused):
                    film.run(redo_dir, film_path, "shot", redo=[1], drain_only=True)
            self.assertTrue(seg1_clip.is_file())
            self.assertEqual(film.Job(redo_dir).state["segs"]["0"]["cny"], 0.25)

    # Value: protects=workbench/segments.py assemble and _execute_rewrite_targets pause/drain_only guards and concurrent error precedence; fails_when=drain_only invokes media.join or paid rewrite.rewrite, pause writes bogus errors into prompt-rewrite.json or marks applied=True, or JobPaused hides RewriteFatalError; why_new=no existing test calls segments.assemble or segments.rewrite_prompts under pause or drain_only; seam=none; no_claim=live LLM prompt rewriting or real ffmpeg assembly (mocked rewrite.rewrite and media.join; unit only)
    def test_segments_assemble_and_rewrite_prompts_honor_pause_and_drain_only(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = _sample_film(base, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            out = base / "seg-ops"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            segs = film.plan(script["shots"])
            self.assertGreaterEqual(len(segs), 2)
            for s in segs:
                for p in film.refs(script, s, "shot"):
                    if p["kind"] == "frame":
                        (out / "frames" / f"s{s['idx'] + 1}-{p['shot'] + 1}.png").write_bytes(b"png")
                (out / "clips" / f"seg{s['idx'] + 1}.mp4").write_bytes(b"mp4-data")

            base_req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "assemble", "film": script,
            }
            asm_status = segments.assembly_status(base_req)
            self.assertTrue(asm_status["ready"])
            asm_edit = {"version": asm_status["version"], "revision": "asm-rev1", "applied": False, "generated": False}
            (out / "inputs" / "assembly-edit.json").write_text(json.dumps(asm_edit), encoding="utf-8")

            # 1. segments.assemble refuses media.join on drain_only=True and on active control.json pause.
            with mock.patch.object(media, "join", side_effect=AssertionError("must not join on drain_only")):
                with self.assertRaises(control.JobPaused):
                    segments.assemble({**base_req, "drain_only": True})
            self.assertFalse(json.loads((out / "inputs" / "assembly-edit.json").read_text(encoding="utf-8"))["applied"])

            _write_control(out, "pause", "op-asm")
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-asm"}), \
                 mock.patch.object(media, "join", side_effect=AssertionError("must not join while paused")):
                with self.assertRaises(control.JobPaused):
                    segments.assemble(base_req)
            self.assertFalse(json.loads((out / "inputs" / "assembly-edit.json").read_text(encoding="utf-8"))["applied"])
            (out / "inputs" / "control.json").unlink()

            # 2. segments.rewrite_prompts refuses LLM rewrite on drain_only=True and on control.json pause
            #    without polluting prompt-rewrite.json errors or marking applied=True.
            rw_plan = {
                "mode": "batch",
                "revision": "rw-rev1",
                "applied": False,
                "completed": [],
                "errors": {},
                "targets": [
                    {"number": 1, "prompt": "第1段中文提示词", "base_revision": None, "base_source_version": ""},
                    {"number": 2, "prompt": "第2段中文提示词", "base_revision": None, "base_source_version": ""},
                ],
            }
            (out / "inputs" / "prompt-rewrite.json").write_text(json.dumps(rw_plan, ensure_ascii=False), encoding="utf-8")
            rw_req = {**base_req, "operation": "rewrite_prompts", "segment_revision": "rw-rev1"}

            with mock.patch.object(rewrite, "rewrite", side_effect=AssertionError("must not rewrite on drain_only")):
                with self.assertRaises(control.JobPaused):
                    segments.rewrite_prompts({**rw_req, "drain_only": True})
            saved_plan = json.loads((out / "inputs" / "prompt-rewrite.json").read_text(encoding="utf-8"))
            self.assertFalse(saved_plan["applied"])
            self.assertEqual(saved_plan["errors"], {})

            _write_control(out, "pause", "op-rw")
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-rw"}), \
                 mock.patch.object(rewrite, "rewrite", side_effect=AssertionError("must not rewrite while paused")):
                with self.assertRaises(control.JobPaused):
                    segments.rewrite_prompts(rw_req)
            saved_plan2 = json.loads((out / "inputs" / "prompt-rewrite.json").read_text(encoding="utf-8"))
            self.assertFalse(saved_plan2["applied"])
            self.assertEqual(saved_plan2["errors"], {})
            (out / "inputs" / "control.json").unlink()

            # 3. Multi-target rewrite_prompts concurrent error precedence: RewriteFatalError beats JobPaused.
            barrier = threading.Barrier(2)

            def fake_rewrite(zh_text, n_images, seconds, aspect, **kw):
                barrier.wait(timeout=5)
                if "第1段" in zh_text:
                    raise control.JobPaused()
                raise rewrite.RewriteFatalError("auth 401")

            with mock.patch.object(rewrite, "rewrite", side_effect=fake_rewrite):
                with self.assertRaises(rewrite.RewriteFatalError):
                    segments.rewrite_prompts(rw_req)
            saved_plan3 = json.loads((out / "inputs" / "prompt-rewrite.json").read_text(encoding="utf-8"))
            self.assertFalse(saved_plan3["applied"])
            self.assertNotIn("1", saved_plan3["errors"])
            self.assertIn("2", saved_plan3["errors"])


class LogAlertGoldenTest(unittest.TestCase):
    """ENG-H5 / DES-H3: Python alert classifier matches shared golden fixture."""

    def test_golden_log_alert_fixture(self):
        from h3ref import control

        fixture = json.loads((ROOT / "tests" / "fixtures" / "log_alerts_golden.json").read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                tracker = control.LogAlertTracker()
                levels = [tracker.feed_line(line) for line in case["lines"]]
                self.assertEqual(levels, case["expected_levels"])
                self.assertEqual(tracker.counts, case["expected_counts"])
                self.assertEqual(tracker.seq, case["expected_counts"]["warn"] + case["expected_counts"]["error"])


class JobsLifecycleAndGuardsTest(unittest.TestCase):
    """ENG-H2/H3/H6 & ENG2-H1/H4: RunState settlement, races, Windows mutex, unsettled_tasks, 0-stat summaries."""

    def test_stop_posix_group_pid_guard_and_permission_error(self):
        from types import SimpleNamespace
        from workbench import jobs

        # pid=1 or own pgrp must NOT call os.killpg; falls back to child.terminate().
        child = mock.Mock(pid=1)
        killpg = mock.Mock()
        with mock.patch.object(jobs, "os", SimpleNamespace(name="posix", killpg=killpg, getpgrp=lambda: 9999)):
            jobs.stop_posix_group(child)
        killpg.assert_not_called()
        child.terminate.assert_called_once()

        own_child = mock.Mock(pid=9999)
        with mock.patch.object(jobs, "os", SimpleNamespace(name="posix", killpg=killpg, getpgrp=lambda: 9999)):
            jobs.stop_posix_group(own_child)
        killpg.assert_not_called()
        own_child.terminate.assert_called_once()

        # PermissionError during POSIX group cleanup is treated as unverified failure, not ProcessLookupError.
        perm_child = mock.Mock(pid=54321)
        with mock.patch.object(jobs, "os", SimpleNamespace(name="posix", killpg=mock.Mock(side_effect=PermissionError("EPERM")), getpgrp=lambda: 9999)), \
             mock.patch.object(jobs, "signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)):
            with self.assertRaises(PermissionError):
                jobs.stop_posix_group(perm_child)

    def test_windows_cleanup_failed_mutex_never_clears_via_worker_locked(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            rec = {
                "id": "win-stuck", "kind": "one", "demo": False, "output_dir": str(root / "out"),
                "created_at": "2026-11-26T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "pid": 43210, "cleanup_failed": True, "lang": "en", "operation": "pipeline",
            }
            runner.records[rec["id"]] = rec
            runner.save(rec)
            with mock.patch.object(jobs.os, "name", "nt"), \
                 mock.patch.object(jobs, "process_alive", return_value=True):
                with self.assertRaises(jobs.InputError):
                    runner.available()
                self.assertEqual(rec.get("pid"), 43210)
            # Once windows_process_alive returns False, stale pid is cleared and cleanup_resolved set.
            with mock.patch.object(jobs.os, "name", "nt"), \
                 mock.patch.object(jobs, "process_alive", return_value=False):
                runner.available()
                self.assertNotIn("pid", rec)
                self.assertTrue(rec.get("cleanup_resolved"))

    @unittest.skipIf(os.name == "nt", "POSIX read-only lock and restart orphan test")
    def test_readonly_archive_lock_does_not_wedge_and_restart_orphan_protects_runtime(self):
        import fcntl
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)
            # 1. Read-only 0444 unlocked archive lock must NOT wedge available().
            arch_out = root / "archive-out"
            (arch_out / "inputs").mkdir(parents=True)
            ro_lock = arch_out / "inputs" / "worker.lock"
            ro_lock.write_bytes(b"")
            ro_lock.chmod(0o444)
            arch_rec = {
                "id": "arch1", "kind": "one", "demo": False, "output_dir": str(arch_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline",
            }
            (storage / "jobs" / "arch1.json").write_text(json.dumps(arch_rec), encoding="utf-8")

            # 2. Locked stopping record survives restart as interrupted with pid retained & blocks has_active_video_work().
            orp_out = root / "orphan-out"
            (orp_out / "inputs").mkdir(parents=True)
            orp_lock = orp_out / "inputs" / "worker.lock"
            with orp_lock.open("a+b") as lh:
                fcntl.flock(lh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    orp_rec = {
                        "id": "orp1", "kind": "film", "demo": False, "output_dir": str(orp_out),
                        "created_at": "2026-11-26T00:01:00+0000", "status": "stopping", "error": None,
                        "pid": 88888, "lang": "en", "operation": "pipeline",
                    }
                    (storage / "jobs" / "orp1.json").write_text(json.dumps(orp_rec), encoding="utf-8")
                    runner = jobs.Jobs(root, storage)
                    self.addCleanup(runner.close)
                    self.assertEqual(runner.records["orp1"]["status"], "interrupted")
                    self.assertEqual(runner.records["orp1"].get("pid"), 88888)
                    self.assertTrue(runner.has_active_work())
                    self.assertTrue(runner.has_active_video_work())
                    with self.assertRaises(jobs.InputError):
                        runner.available()
                finally:
                    fcntl.flock(lh.fileno(), fcntl.LOCK_UN)
            # Once lock is released, available() succeeds even with 0444 archive present.
            runner.available()
            self.assertFalse(runner.has_active_video_work())

    def test_stop_a_resume_b_race_returns_immutable_a_outcome_and_leaked_stdout_settles(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": True, "output_dir": str(out), "lang": "en", "operation": "pipeline"}),
                encoding="utf-8",
            )
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            worker = root / "sleeper.py"
            worker.write_text("import time, sys\nprint('ready', flush=True)\ntime.sleep(30)\n", encoding="utf-8")
            rec = {
                "id": "race-1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-A",
            }
            runner.records["race-1"] = rec
            runner.save(rec)
            with mock.patch.object(jobs, "command", return_value=[sys.executable, "-u", str(worker)]):
                runner.launch(rec, {"kind": "one", "demo": True, "output_dir": str(out), "lang": "en"}, dict(os.environ))
                deadline = time.monotonic() + 5
                while rec["status"] != "running" and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(rec["status"], "running")

                http_status, payload = runner.stop("race-1", operation_id="op-A", wait_seconds=5.0)
                self.assertEqual(http_status, 200)
                self.assertEqual(payload["status"], "stopped")
                self.assertEqual(payload["operation_id"], "op-A")
                # Idempotent replay on matching operation_id returns 200; mismatch returns 409.
                replay_status, replay_payload = runner.stop("race-1", operation_id="op-A", wait_seconds=1.5)
                self.assertEqual(replay_status, 200)
                self.assertEqual(replay_payload["status"], "stopped")
                with self.assertRaises(jobs.OperationMismatchError):
                    runner.stop("race-1", operation_id="op-STALE")

    def test_unsettled_tasks_covers_staged_reroll_one_terminal_and_corrupt_json(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "film-job"
            (out / "inputs" / "segment-rev1").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {"0": {"file": "seg1.mp4", "cny": 0.1}}}), encoding="utf-8")
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "previous": {"file": "seg1.mp4", "cny": 0.1},
            }), encoding="utf-8")
            (out / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({
                "frames": {}, "segs": {"0": {"task": "staged-live-task", "submitted": 1.0}},
            }), encoding="utf-8")
            items, unreadable = jobs.unsettled_tasks(out, "film")
            self.assertFalse(unreadable)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["kind"], "segment_edit")
            self.assertEqual(items[0]["task_id"], "staged-live-task")

            # kind == "one" terminal_failed is NOT unsettled; active task without clip IS unsettled.
            one_out = Path(tmp) / "one-job"
            one_out.mkdir()
            (one_out / "state.json").write_text(json.dumps({"task": "t-term", "terminal_failed": True}), encoding="utf-8")
            one_items, one_unreadable = jobs.unsettled_tasks(one_out, "one")
            self.assertEqual(one_items, [])
            self.assertFalse(one_unreadable)

            (one_out / "state.json").write_text(json.dumps({"task": "t-live"}), encoding="utf-8")
            one_items2, _ = jobs.unsettled_tasks(one_out, "one")
            self.assertEqual(len(one_items2), 1)
            self.assertEqual(one_items2[0]["task_id"], "t-live")

            # Corrupt state.json degrades with state_unreadable=True instead of raising.
            (one_out / "state.json").write_text("{corrupt", encoding="utf-8")
            corrupt_items, corrupt_unreadable = jobs.unsettled_tasks(one_out, "one")
            self.assertEqual(corrupt_items, [])
            self.assertTrue(corrupt_unreadable)

    def test_warm_settled_summaries_do_zero_stat_calls_and_deleted_output_dir_degrades(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            rec = {
                "id": "settled-1", "kind": "film", "demo": True, "output_dir": str(root / "missing-dir"),
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-s1",
                "title": "已删除目录历史片",
                "progress_summary": {"frames": 2, "frames_total": 2, "clips": 1, "clips_total": 1},
                "cost_cny": 0.42, "has_unsettled_tasks": False, "state_unreadable": False,
                "log_alert_seq": 0, "log_alert_counts": {"warn": 0, "error": 0},
            }
            runner.records["settled-1"] = rec
            runner.save(rec)
            # Warm call should perform ZERO Path.stat calls for persisted settled record.
            with mock.patch.object(Path, "stat", side_effect=AssertionError("warm settled summaries must not stat")):
                rows = runner.summaries()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "已删除目录历史片")
            self.assertEqual(rows[0]["progress"]["clips_total"], 1)
            self.assertEqual(rows[0]["cost_cny"], 0.42)

            # Deleted output_dir on full snapshot degrades cleanly instead of HTTP 500.
            snap = runner.snapshot("settled-1", include_logs=False)
            self.assertTrue(snap["output_dir_missing"])
            self.assertIsNone(snap["logs"])
            self.assertEqual(snap["storyboard"], [])
            self.assertEqual(snap["segments"], [])
            self.assertEqual(snap["active_tasks"], [])

    def test_stop_a_resume_b_interleaving_keeps_immutable_a_outcome_and_b_child(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            (out / "inputs").mkdir(parents=True)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            child_a = mock.Mock(pid=11111)
            child_b = mock.Mock(pid=22222)
            rec = {
                "id": "job-ab", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-A", "pid": 11111,
            }
            runner.records["job-ab"] = rec
            runner.children["job-ab"] = child_a
            run_state_a = jobs.RunState("op-A")
            runner._run_states["job-ab"] = run_state_a

            def fake_stop_child(ch):
                # A settles, then B resumes on the SAME job_id before stop(A) reads post-wait state!
                with runner.lock:
                    if runner.children.get("job-ab") is child_a:
                        runner.children.pop("job-ab", None)
                    run_state_a.outcome = jobs.RunOutcome("job-ab", "stopped", "op-A")
                    # Immediately start op-B on the same record before releasing stop(A).
                    rec.update(status="running", operation_id="op-B", pid=22222)
                    runner.children["job-ab"] = child_b
                    runner._run_states["job-ab"] = jobs.RunState("op-B")
                    run_state_a.event.set()

            with mock.patch.object(jobs, "stop_child", side_effect=fake_stop_child):
                status, payload = runner.stop("job-ab", operation_id="op-A", wait_seconds=2.0)
            self.assertEqual(status, 200)
            self.assertEqual(payload["status"], "stopped")
            self.assertEqual(payload["operation_id"], "op-A")
            self.assertIs(runner.children.get("job-ab"), child_b)
            # Clean mock child so runner.close() doesn't signal fake pid 22222.
            runner.children.pop("job-ab", None)

    def test_cleanup_failed_with_zero_exit_blocks_post_exit_mutations(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "film-out"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": [1]}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            rec = {
                "id": "cf-zero", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-cf",
            }
            runner.records["cf-zero"] = rec
            fake_proc = mock.MagicMock(pid=777777, stdout=iter(["done\n"]), wait=lambda *a, **k: 0)
            req = {"kind": "film", "demo": False, "frames": "shot", "output_dir": str(out), "operation": "pipeline", "lang": "en"}
            with mock.patch("subprocess.Popen", return_value=fake_proc), \
                 mock.patch.object(jobs, "stop_posix_descendants_on_exit"), \
                 mock.patch.object(jobs, "stop_child", side_effect=PermissionError("EPERM")), \
                 mock.patch("workbench.segments.record_assembly", side_effect=AssertionError("must not assemble")):
                runner.run(rec, req, {})
            self.assertEqual(rec["status"], "failed")
            self.assertTrue(rec.get("cleanup_failed"))
            self.assertEqual(rec.get("pid"), 777777)
            self.assertEqual(json.loads((out / "inputs" / "review.json").read_text(encoding="utf-8"))["dirty_segments"], [1])

    def test_pre_spawn_pause_and_stop_and_launch_rollback_and_control_write_rollback(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            (out / "inputs").mkdir(parents=True)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            # 1. Pre-spawn pausing / stopping settles without Popen.
            for pre_status, expected in (("pausing", "paused"), ("stopping", "stopped")):
                jid = f"pre-{pre_status}"
                rec = {
                    "id": jid, "kind": "one", "demo": True, "output_dir": str(out),
                    "created_at": "2026-11-26T00:00:00+0000", "status": pre_status, "error": None,
                    "lang": "en", "operation": "pipeline", "operation_id": f"op-{pre_status}",
                }
                runner.records[jid] = rec
                rs = jobs.RunState(rec["operation_id"])
                runner._run_states[jid] = rs
                with mock.patch("subprocess.Popen", side_effect=AssertionError("must not spawn")):
                    runner.run(rec, {"kind": "one", "demo": True, "output_dir": str(out), "lang": "en"}, {}, rs)
                self.assertEqual(rec["status"], expected)
                self.assertIsNone(rec["error"])
                self.assertTrue(rs.event.is_set())
                self.assertEqual(rs.outcome.status, expected)

            # 2. Launch thread.start failure rolls queued back to failed so available() stays unwedged.
            bad_rec = {
                "id": "launch-fail", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-lf",
            }
            runner.records["launch-fail"] = bad_rec
            with mock.patch.object(jobs.threading.Thread, "start", side_effect=RuntimeError("thread exhausted")):
                with self.assertRaisesRegex(RuntimeError, "thread exhausted"):
                    runner.launch(bad_rec, {"kind": "one", "demo": True, "output_dir": str(out), "lang": "en"}, {})
            self.assertEqual(bad_rec["status"], "failed")
            self.assertNotIn("launch-fail", runner._run_states)
            runner.available()

            # 3. pause() control.json write failure rolls back status and raises ControlWriteError;
            #    stop() rolls back on record save failure, but on control.json failure logs [WARN]
            #    and continues killing the local child process tree.
            live_rec = {
                "id": "ctrl-fail", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-cf2",
            }
            runner.records["ctrl-fail"] = live_rec
            def fail_control_write(job_dir, payload):
                raise OSError("ENOSPC")

            with mock.patch.object(jobs.control, "write_control_file", side_effect=fail_control_write):
                with self.assertRaises(jobs.ControlWriteError):
                    runner.pause("ctrl-fail", operation_id="op-cf2")
                self.assertEqual(live_rec["status"], "running")

            # If record save itself fails, both pause() and stop() roll back and raise ControlWriteError.
            with mock.patch.object(runner, "save", side_effect=OSError("disk full")):
                with self.assertRaises(jobs.ControlWriteError):
                    runner.pause("ctrl-fail", operation_id="op-cf2")
                self.assertEqual(live_rec["status"], "running")
                with self.assertRaises(jobs.ControlWriteError):
                    runner.stop("ctrl-fail", operation_id="op-cf2")
                self.assertEqual(live_rec["status"], "running")

            # On /stop, control.json OSError warns in job log and still invokes stop_child().
            stop_rs = jobs.RunState("op-cf2")
            runner._run_states["ctrl-fail"] = stop_rs
            fake_child = mock.Mock(pid=44444)
            runner.children["ctrl-fail"] = fake_child
            killed_event = threading.Event()

            def _fake_kill(ch):
                killed_event.set()
                with runner.lock:
                    live_rec.update(status="stopped", error=None)
                    runner.children.pop("ctrl-fail", None)
                    stop_rs.outcome = jobs.RunOutcome("ctrl-fail", "stopped", "op-cf2")
                    stop_rs.event.set()

            with mock.patch.object(jobs.control, "write_control_file", side_effect=fail_control_write), \
                 mock.patch.object(jobs, "stop_child", side_effect=_fake_kill):
                code, body = runner.stop("ctrl-fail", operation_id="op-cf2", wait_seconds=2.0)
            self.assertEqual(code, 200)
            self.assertEqual(body["status"], "stopped")
            self.assertTrue(killed_event.is_set())
            log_text = (runner.storage / "jobs" / "ctrl-fail.log").read_text(encoding="utf-8")
            self.assertIn("[WARN]", log_text)
            runner._run_states.pop("ctrl-fail", None)

    @unittest.skipIf(os.name == "nt", "POSIX setsid leaked stdout FD test")
    def test_jobs_run_settles_with_setsid_leaked_stdout_fd_and_exit_75(self):
        import signal
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            (out / "inputs").mkdir(parents=True)
            pid_file = root / "grandchild.pid"
            worker = root / "leaker.py"
            worker.write_text(
                "import os, subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], "
                "stdout=sys.stdout, stderr=sys.stderr, start_new_session=True, close_fds=False)\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
                "print('paused now', flush=True)\n"
                "sys.exit(75)\n",
                encoding="utf-8",
            )
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            def _cleanup_grandchild():
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
                    except (OSError, ValueError):
                        pass

            self.addCleanup(_cleanup_grandchild)
            rec = {
                "id": "leak-75", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-leak",
            }
            runner.records["leak-75"] = rec
            t0 = time.monotonic()
            with mock.patch.object(jobs, "command", return_value=[sys.executable, "-u", str(worker)]):
                runner.run(rec, {"kind": "one", "demo": True, "output_dir": str(out), "lang": "en"}, {})
            elapsed = time.monotonic() - t0
            self.assertEqual(rec["status"], "paused")
            self.assertLess(elapsed, 6.0)

    def test_delete_guards_force_ack_and_io_side_effects(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "out-del"
            (out / "inputs").mkdir(parents=True)
            marker = out / "keep.txt"
            marker.write_text("user media", encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"task": "live-one-task"}), encoding="utf-8")
            rec = {
                "id": "del-1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-d1",
            }
            runner.records["del-1"] = rec
            runner.save(rec)
            runner.append_job_log("del-1", "line 1\n", record=rec)

            # Active status cannot be deleted even with force=True, acknowledge_unsettled=True.
            rec["status"] = "pausing"
            with self.assertRaises(jobs.JobControlStateError):
                runner.delete("del-1", force=True, acknowledge_unsettled=True)
            rec["status"] = "paused"

            # Unsettled task blocks plain delete or force without literal True acknowledge_unsettled.
            with self.assertRaises(jobs.DeleteBlockedError) as ctx:
                runner.delete("del-1")
            self.assertEqual(len(ctx.exception.blocking_items), 1)
            with self.assertRaises(jobs.DeleteBlockedError):
                runner.delete("del-1", force=True, acknowledge_unsettled="true")

            # DeleteIOError side_effects="none" if log unlink fails; "partial" if json unlink fails after log.
            with mock.patch.object(jobs, "_unlink_with_retry", side_effect=PermissionError("log locked")):
                with self.assertRaises(jobs.DeleteIOError) as io_none:
                    runner.delete("del-1", force=True, acknowledge_unsettled=True)
                self.assertEqual(io_none.exception.side_effects, "none")

            calls = {"n": 0}
            real_unlink = jobs._unlink_with_retry
            def fail_second(p):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise PermissionError("json locked")
                return real_unlink(p)

            with mock.patch.object(jobs, "_unlink_with_retry", side_effect=fail_second):
                with self.assertRaises(jobs.DeleteIOError) as io_part:
                    runner.delete("del-1", force=True, acknowledge_unsettled=True)
                self.assertEqual(io_part.exception.side_effects, "partial")
            self.assertIn("del-1", runner.records)

            # Successful forced delete removes metadata & log, preserves output_dir on disk.
            res = runner.delete("del-1", force=True, acknowledge_unsettled=True)
            self.assertEqual(res, {"deleted": True, "id": "del-1"})
            self.assertNotIn("del-1", runner.records)
            self.assertFalse((runner.storage / "jobs" / "del-1.json").exists())
            self.assertTrue(marker.is_file())

    def test_resume_retrieve_only_and_snapshot_recovery_cost_active_tasks(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "one-ret"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "prompt.txt").write_text("hello", encoding="utf-8")
            (out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": True, "output_dir": str(out), "lang": "en",
                            "prompt": "hello", "seconds": 5, "aspect": "9:16", "images": [], "operation": "pipeline"}),
                encoding="utf-8",
            )
            (out / "state.json").write_text(json.dumps({"task": "rh-task-1", "cny": None, "run_s": 12.5, "h3": "h3 text"}), encoding="utf-8")
            rec = {
                "id": "ret-1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-r1",
            }
            runner.records["ret-1"] = rec
            runner.save(rec)
            snap = runner.snapshot("ret-1", include_logs=False)
            self.assertEqual(snap["recovery_action"], "retrieve_only")
            self.assertEqual(snap["cost"]["gpu_seconds"], 12.5)
            self.assertEqual(snap["active_tasks"], [])  # settled => empty

            # Wrong operation_id rejected with OperationMismatchError.
            with self.assertRaises(jobs.OperationMismatchError):
                runner.resume("ret-1", {}, intent="retrieve_only", operation_id="wrong")

            # Valid retrieve_only writes drain_only=True in request.json.
            with mock.patch.object(runner, "launch"):
                runner.resume("ret-1", {}, intent="retrieve_only", operation_id="op-r1")
            saved_req = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertTrue(saved_req.get("drain_only"))

            # No retrievable task raises resume_retrieve_none.
            rec["status"] = "paused"
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            with self.assertRaises(jobs.InputError) as no_ret:
                runner.resume("ret-1", {}, intent="retrieve_only")
            self.assertEqual(no_ret.exception.key, "resume_retrieve_none")

    def test_read_log_chunk_growth_rotation_oversized_redaction_utf8_and_symlink(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            secret = "sk-super-secret-token-9876543210"
            runner.remember_secrets({"LLM_API_KEY": secret})
            rec = {
                "id": "log-1", "kind": "one", "demo": True, "output_dir": str(root / "o"),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline",
            }
            runner.records["log-1"] = rec
            log_path = runner.storage / "jobs" / "log-1.log"

            # 1. Incremental growth 100B -> +100B -> +5000B keeps generation stable, reset=False, zero duplicates.
            part1 = ("A" * 95 + "\n")
            part2 = ("B" * 95 + "\n")
            part3 = ("C" * 99 + "\n") * 50
            log_path.write_text(part1, encoding="utf-8")
            c1 = runner.read_log_chunk("log-1", offset=0, limit=100000)
            self.assertFalse(c1["reset"])
            self.assertIsNotNone(c1["generation"])
            self.assertEqual(c1["chunk"], part1)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(part2)
            c2 = runner.read_log_chunk("log-1", offset=c1["next_offset"], limit=100000, generation=c1["generation"])
            self.assertFalse(c2["reset"])
            self.assertEqual(c2["generation"], c1["generation"])
            self.assertEqual(c2["chunk"], part2)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(part3)
            c3 = runner.read_log_chunk("log-1", offset=c2["next_offset"], limit=100000, generation=c2["generation"])
            self.assertFalse(c3["reset"])
            self.assertEqual(c3["chunk"], part3)

            # 2. Equal-size replacement changing first line forces reset=True.
            replaced = "Z" * (len(part1) - 1) + "\n" + part2 + part3
            self.assertEqual(len(replaced), len(part1 + part2 + part3))
            log_path.write_text(replaced, encoding="utf-8")
            c_rot = runner.read_log_chunk("log-1", offset=c1["next_offset"], limit=100000, generation=c1["generation"])
            self.assertTrue(c_rot["reset"])
            self.assertNotEqual(c_rot["generation"], c1["generation"])
            self.assertTrue(c_rot["chunk"].startswith("ZZZZ"))

            # 3. Single 150KB line with limit=100000 advances past line with truncation marker (even while running).
            big_line = ("X" * 150000) + "\nafter\n"
            log_path.write_text(big_line, encoding="utf-8")
            c_big = runner.read_log_chunk("log-1", offset=0, limit=100000)
            self.assertIn("[line truncated:", c_big["chunk"])
            self.assertEqual(c_big["next_offset"], 150001)
            self.assertTrue(c_big["truncated"])
            c_after = runner.read_log_chunk("log-1", offset=c_big["next_offset"], limit=100000, generation=c_big["generation"])
            self.assertEqual(c_after["chunk"], "after\n")
            self.assertFalse(c_after["truncated"])

            # 4. Bisected secret and multibyte UTF-8 split at arbitrary offset never leak secret.
            rec["status"] = "succeeded"
            mid_text = f"first\nprefix 中文 {secret} tail\n"
            raw_bytes = mid_text.encode("utf-8")
            log_path.write_bytes(raw_bytes)
            # Offset right in the middle of the secret!
            secret_pos = raw_bytes.index(secret.encode("utf-8")) + 8
            c_sec = runner.read_log_chunk("log-1", offset=secret_pos, limit=100000)
            self.assertNotIn("secret", c_sec["chunk"])
            self.assertNotIn("9876543210", c_sec["chunk"])
            self.assertIn("[REDACTED]", c_sec["chunk"])
            self.assertIn("tail\n", c_sec["chunk"])
            # Offset in the middle of multibyte UTF-8 char '中'.
            utf8_pos = raw_bytes.index("中".encode("utf-8")) + 1
            c_utf = runner.read_log_chunk("log-1", offset=utf8_pos, limit=100000)
            self.assertNotIn(secret, c_utf["chunk"])
            self.assertIn("tail\n", c_utf["chunk"])

            # 5. Symlinked .log rejected with JobLogUnsafeError.
            target = root / "outside.txt"
            target.write_text("secret file\n", encoding="utf-8")
            log_path.unlink()
            log_path.symlink_to(target)
            with self.assertRaises(jobs.JobLogUnsafeError):
                runner.read_log_chunk("log-1", offset=0, limit=100000)

    # Value: protects=workbench/jobs.py _build_active_tasks live progress extraction and _compute_recovery_action film routing & blocking_target; fails_when=active one/film snapshots drop live_progress/frames/rewrite/segment tasks or film recovery_action misroutes retrieve_only, resume_frames, resume_pipeline, or jump_blocker; why_new=existing snapshot test only asserts active_tasks==[] on settled jobs and tests recovery_action on one kind=one case; seam=none; no_claim=frontend rendering of active_tasks (backend snapshot contract only)
    def test_snapshot_active_tasks_and_film_recovery_action_routing(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            # 1. Active kind="one" builds active_tasks from live_progress and from saved comfyui task fallback.
            one_out = root / "one-active"
            (one_out / "inputs").mkdir(parents=True)
            (one_out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": False, "output_dir": str(one_out), "lang": "en",
                            "prompt": "demo", "seconds": 5, "aspect": "9:16", "images": [], "operation": "pipeline"}),
                encoding="utf-8",
            )
            (one_out / "state.json").write_text(json.dumps({
                "task": "comfy-one-1", "provider": "comfyui", "comfyui_url": "https://node-one.trycloudflare.com",
                "live_progress": {"stage": "sampling", "step": 4, "max_steps": 20, "node_label": "node-one", "vram_used_gb": 12.5, "vram_total_gb": 40.0, "elapsed_s": 18, "queued": False},
            }), encoding="utf-8")
            runner.records["one-act"] = {
                "id": "one-act", "kind": "one", "demo": False, "output_dir": str(one_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-oa",
            }
            snap_one_lp = runner.snapshot("one-act", include_logs=False)
            self.assertEqual(len(snap_one_lp["active_tasks"]), 1)
            self.assertEqual(snap_one_lp["active_tasks"][0]["kind"], "segment")
            self.assertEqual(snap_one_lp["active_tasks"][0]["step"], 4)
            self.assertEqual(snap_one_lp["active_tasks"][0]["node_label"], "node-one")
            self.assertIsNone(snap_one_lp["recovery_action"])

            (one_out / "state.json").write_text(json.dumps({
                "task": "comfy-one-1", "provider": "comfyui", "comfyui_url": "https://node-one.trycloudflare.com",
            }), encoding="utf-8")
            snap_one_fb = runner.snapshot("one-act", include_logs=False)
            self.assertEqual(snap_one_fb["active_tasks"][0]["stage"], "comfyui")
            self.assertEqual(snap_one_fb["active_tasks"][0]["node_label"], "node-one.trycloudflare.com")

            # 2. Active kind="film" builds active_tasks across frames, rewrite_prompts, and video segment phases.
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            f_out = root / "film-active"
            (f_out / "inputs").mkdir(parents=True)
            (f_out / "frames").mkdir(parents=True)
            (f_out / "clips").mkdir(parents=True)
            (f_out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req_film = {
                "kind": "film", "demo": False, "output_dir": str(f_out), "lang": "en",
                "frames": "shot", "operation": "frames", "film": script,
            }
            (f_out / "inputs" / "request.json").write_text(json.dumps(req_film), encoding="utf-8")
            (f_out / "frames" / "s1-1.png").write_bytes(b"png")
            (f_out / "state.json").write_text(json.dumps({
                "frames": {
                    "s1-1": {"file": str(f_out / "frames" / "s1-1.png"), "cny": 0.1},
                    "s1-2": {"error": "apimart 500", "task_failed": True},
                },
                "segs": {},
            }), encoding="utf-8")
            f_rec = {
                "id": "film-act", "kind": "film", "demo": False, "output_dir": str(f_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-fa",
            }
            runner.records["film-act"] = f_rec
            snap_fr = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_fr["active_tasks"], [{"kind": "frames", "done": 1, "failed": 1, "total": 4, "stage": "frames"}])

            # All 4 frames ready + review confirmed -> rewrite_prompts active_tasks.
            for seg_obj in film.plan(script["shots"]):
                for pic_obj in film.refs(script, seg_obj, "shot"):
                    if pic_obj["kind"] == "frame":
                        (f_out / "frames" / f"s{seg_obj['idx'] + 1}-{pic_obj['shot'] + 1}.png").write_bytes(b"png")
            (f_out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rev_ver = runner.snapshot("film-act", include_logs=False)["review"]["version"]
            (f_out / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": rev_ver, "dirty_segments": []}), encoding="utf-8")
            (f_out / "inputs" / "request.json").write_text(json.dumps({**req_film, "operation": "rewrite_prompts"}), encoding="utf-8")
            f_rec["operation"] = "rewrite_prompts"
            (f_out / "inputs" / "prompt-rewrite.json").write_text(json.dumps({
                "mode": "batch", "revision": "rw1", "applied": False,
                "targets": [{"number": 1}, {"number": 2}], "completed": [1],
            }), encoding="utf-8")
            snap_rw = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_rw["active_tasks"], [{"kind": "rewrite", "done": 1, "total": 2}])
            (f_out / "inputs" / "prompt-rewrite.json").unlink()

            # Pipeline video phase with seg 1 ComfyUI live_progress and seg 2 RunningHub task_pending.
            (f_out / "inputs" / "request.json").write_text(json.dumps({**req_film, "operation": "pipeline"}), encoding="utf-8")
            f_rec["operation"] = "pipeline"
            (f_out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {
                        "task": "comfy-s1", "provider": "comfyui", "comfyui_url": "https://gpu-a.trycloudflare.com",
                        "live_progress": {"stage": "sampling", "step": 7, "max_steps": 20, "queued": False},
                    },
                    "1": {"task": "rh-s2", "provider": "runninghub"},
                },
            }), encoding="utf-8")
            snap_seg = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(len(snap_seg["active_tasks"]), 2)
            self.assertEqual(snap_seg["active_tasks"][0]["number"], 1)
            self.assertEqual(snap_seg["active_tasks"][0]["step"], 7)
            self.assertEqual(snap_seg["active_tasks"][0]["node_label"], "gpu-a.trycloudflare.com")
            self.assertEqual(snap_seg["active_tasks"][1]["number"], 2)
            self.assertEqual(snap_seg["active_tasks"][1]["stage"], "runninghub")

            # 3. Settled kind="film" _compute_recovery_action & blocking_target routing matrix.
            f_rec["status"] = "paused"
            # (a) Pipeline paused: seg 1 task_pending + seg 2 terminal_failed -> retrieve_only + blocking_target seg 2.
            (f_out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"task": "rh-s1", "provider": "runninghub"},
                    "1": {"task": "rh-s2", "provider": "runninghub", "terminal_failed": True, "error": "OOM"},
                },
            }), encoding="utf-8")
            snap_ret_seg = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_ret_seg["recovery_action"], "retrieve_only")
            self.assertEqual(snap_ret_seg["blocking_target"], {"kind": "segment", "key_or_number": 2})

            # (b) Pipeline paused: seg 1 done, seg 2 unsubmitted -> resume_pipeline, no blocker.
            (f_out / "clips" / "seg1.mp4").write_bytes(b"mp4")
            (f_out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {"0": {"file": str(f_out / "clips" / "seg1.mp4"), "cny": 0.1}},
            }), encoding="utf-8")
            snap_res_pipe = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_res_pipe["recovery_action"], "resume_pipeline")
            self.assertIsNone(snap_res_pipe["blocking_target"])

            # (c) Pipeline failed: seg 1 done, seg 2 terminal_failed -> jump_blocker to segment 2.
            f_rec["status"] = "failed"
            (f_out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"file": str(f_out / "clips" / "seg1.mp4"), "cny": 0.1},
                    "1": {"task": "rh-s2", "provider": "runninghub", "terminal_failed": True, "error": "OOM"},
                },
            }), encoding="utf-8")
            snap_jb_seg = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_jb_seg["recovery_action"], "jump_blocker")
            self.assertEqual(snap_jb_seg["blocking_target"], {"kind": "segment", "key_or_number": 2})

            # (d) Frames paused: 3 done + s2-2 task_pending (zero unsubmitted) -> retrieve_only;
            #     remove s2-1 -> unsubmitted frame present -> resume_frames.
            (f_out / "inputs" / "request.json").write_text(json.dumps({**req_film, "operation": "frames"}), encoding="utf-8")
            f_rec.update(status="paused", operation="frames")
            (f_out / "frames" / "s2-2.png").unlink()
            (f_out / "state.json").write_text(json.dumps({
                "frames": {"s2-2": {"task": "api-f4"}},
                "segs": {},
            }), encoding="utf-8")
            snap_ret_fr = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_ret_fr["recovery_action"], "retrieve_only")

            (f_out / "frames" / "s2-1.png").unlink()
            snap_res_fr = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_res_fr["recovery_action"], "resume_frames")

            # (e) Single-frame edit paused with pending task_id -> retrieve_only; submission_unknown -> jump_blocker.
            (f_out / "inputs" / "request.json").write_text(json.dumps({**req_film, "operation": "frame"}), encoding="utf-8")
            f_rec.update(status="paused", operation="frame")
            (f_out / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "task": "fe-paid-1", "applied": False,
            }), encoding="utf-8")
            snap_fe_ret = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_fe_ret["recovery_action"], "retrieve_only")
            (f_out / "inputs" / "frame-edit.json").unlink()

            (f_out / "inputs" / "request.json").write_text(json.dumps({**req_film, "operation": "frames"}), encoding="utf-8")
            f_rec.update(status="failed", operation="frames")
            (f_out / "frames" / "s1-1.png").unlink()
            (f_out / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"submission_unknown": True}},
                "segs": {},
            }), encoding="utf-8")
            snap_jb_fr = runner.snapshot("film-act", include_logs=False)
            self.assertEqual(snap_jb_fr["recovery_action"], "jump_blocker")
            self.assertEqual(snap_jb_fr["blocking_target"], {"kind": "frame", "key_or_number": "s1-1"})


class ManagementRoutesAndContractsTest(unittest.TestCase):
    """DX-H2/H3/H5 & ENG-H4/H5 & ENG2-H3/H4/H5: 6 management APIs, RFC 9457, prefill round-trip, open-folder OS guards."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    def test_pause_stop_optional_json_409_405_202_500_and_origin_rfc9457(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            out = root / "job-ctl"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "ctl-1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-1",
            }
            runner.records["ctl-1"] = rec
            runner.save(rec)

            # Missing X-Workbench header on pause returns RFC 9457 400.
            no_hdr = client.post("/api/jobs/ctl-1/pause", headers={"Origin": "http://localhost", "Accept-Language": "en"})
            self.assertEqual(no_hdr.status_code, 400)
            self.assertEqual(no_hdr.mimetype, "application/problem+json")
            self.assertEqual(no_hdr.get_json()["code"], "origin")

            # 405 Method Not Allowed on management route returns RFC 9457.
            mna = client.get("/api/jobs/ctl-1/pause", headers={"Accept-Language": "en"})
            self.assertEqual(mna.status_code, 405)
            self.assertEqual(mna.mimetype, "application/problem+json")

            # Wrong Content-Type with non-empty body -> 415; malformed JSON -> 400; non-dict JSON -> 400.
            bad_ct = client.post("/api/jobs/ctl-1/pause", data="hello", content_type="text/plain", headers=headers)
            self.assertEqual(bad_ct.status_code, 415)
            self.assertEqual(bad_ct.mimetype, "application/problem+json")
            bad_json = client.post("/api/jobs/ctl-1/pause", data="{bad", content_type="application/json", headers=headers)
            self.assertEqual(bad_json.status_code, 400)
            self.assertEqual(bad_json.mimetype, "application/problem+json")
            bad_arr = client.post("/api/jobs/ctl-1/pause", data="[1]", content_type="application/json", headers=headers)
            self.assertEqual(bad_arr.status_code, 400)
            self.assertEqual(bad_arr.mimetype, "application/problem+json")

            # Stale operation_id -> 409 Conflict RFC 9457.
            stale = client.post("/api/jobs/ctl-1/pause", json={"operation_id": "op-OLD"}, headers=headers)
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.mimetype, "application/problem+json")
            self.assertEqual(stale.get_json()["code"], "job_operation_mismatch")

            # Bodyless POST (0 bytes, no Content-Type) succeeds with 200 -> pausing (and idempotent replay 200).
            p1 = client.post("/api/jobs/ctl-1/pause", headers=headers)
            self.assertEqual(p1.status_code, 200)
            self.assertEqual(p1.get_json()["status"], "pausing")
            p2 = client.post("/api/jobs/ctl-1/pause", json={"operation_id": "op-1"}, headers=headers)
            self.assertEqual(p2.status_code, 200)
            self.assertEqual(p2.get_json()["status"], "pausing")

            # wait_seconds rejects bool/NaN/Inf/out-of-range.
            for bad_wait in (True, -1, 16, "5"):
                bw = client.post("/api/jobs/ctl-1/stop", json={"wait_seconds": bad_wait}, headers=headers)
                self.assertEqual(bw.status_code, 400)
                self.assertEqual(bw.mimetype, "application/problem+json")

            # Slow stop returns 202 flat snapshot + poll_url (event-synchronized, no sleep race).
            rs = jobs_mod.RunState("op-1")
            runner._run_states["ctl-1"] = rs
            runner.children["ctl-1"] = mock.Mock(pid=55555)
            stop_entered = threading.Event()
            stop_release = threading.Event()

            def _slow_stop_child(_ch):
                stop_entered.set()
                stop_release.wait(timeout=5.0)

            with mock.patch.object(jobs_mod, "stop_child", side_effect=_slow_stop_child):
                try:
                    s_slow = client.post("/api/jobs/ctl-1/stop", json={"operation_id": "op-1", "wait_seconds": 0.05}, headers=headers)
                    self.assertTrue(stop_entered.wait(timeout=2.0))
                finally:
                    stop_release.set()
            self.assertEqual(s_slow.status_code, 202)
            body_202 = s_slow.get_json()
            self.assertEqual(body_202["status"], "stopping")
            self.assertEqual(body_202["poll_url"], "/api/jobs/ctl-1")
            self.assertEqual(body_202["id"], "ctl-1")
            runner.children.pop("ctl-1", None)

            # Cleanup failure returns 500 RFC 9457 with job extension.
            rec.update(status="running", operation_id="op-2", pid=66666)
            rs2 = jobs_mod.RunState("op-2")
            runner._run_states["ctl-1"] = rs2
            runner.children["ctl-1"] = mock.Mock(pid=66666)
            with mock.patch.object(jobs_mod, "stop_child", side_effect=PermissionError("EPERM")):
                s_fail = client.post("/api/jobs/ctl-1/stop", json={"operation_id": "op-2", "wait_seconds": 2.0}, headers=headers)
            self.assertEqual(s_fail.status_code, 500)
            self.assertEqual(s_fail.mimetype, "application/problem+json")
            fail_json = s_fail.get_json()
            self.assertEqual(fail_json["code"], "job_stop_cleanup_failed")
            self.assertEqual(fail_json["job"]["status"], "failed")
            self.assertTrue(fail_json["job"]["cleanup_failed"])
            runner.children.pop("ctl-1", None)

            # Settled stopped replay: matching op_id -> 200; missing op_id -> 400; wrong op_id -> 409.
            rec.update(status="stopped", error=None, cleanup_failed=False, operation_id="op-3")
            rec.pop("pid", None)
            runner._run_states.pop("ctl-1", None)
            r_ok = client.post("/api/jobs/ctl-1/stop", json={"operation_id": "op-3"}, headers=headers)
            self.assertEqual(r_ok.status_code, 200)
            r_no_op = client.post("/api/jobs/ctl-1/stop", headers=headers)
            self.assertEqual(r_no_op.status_code, 400)
            self.assertEqual(r_no_op.get_json()["code"], "job_not_active")
            r_bad_op = client.post("/api/jobs/ctl-1/stop", json={"operation_id": "op-other"}, headers=headers)
            self.assertEqual(r_bad_op.status_code, 409)

    def test_delete_open_folder_prefill_logs_include_logs_and_config_rfc9457(self):
        from workbench import server as server_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            secret = "sk-top-secret-config-token-999"
            runner.remember_secrets({"LLM_API_KEY": secret})

            # 1. /api/config invalid field returns RFC 9457 with field + recursive secret redaction.
            cfg_bad = client.post("/api/config", json={"COMFYUI_CONCURRENCY": "999", "persist": False}, headers=headers)
            self.assertEqual(cfg_bad.status_code, 400)
            self.assertEqual(cfg_bad.mimetype, "application/problem+json")
            self.assertEqual(cfg_bad.get_json()["field"], "COMFYUI_CONCURRENCY")

            # 2. open-folder OS security: reject client path, 404 missing dir, macOS .app/.pkg & symlink, Linux headless/xdg-open, Windows UNC.
            out = root / "normal-dir"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "job-of", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-of",
            }
            runner.records["job-of"] = rec
            runner.save(rec)

            c_path = client.post("/api/jobs/job-of/open-folder", json={"path": "/tmp"}, headers=headers)
            self.assertEqual(c_path.status_code, 400)
            self.assertEqual(c_path.get_json()["code"], "open_folder_client_path_forbidden")
            self.assertEqual(c_path.get_json()["field"], "path")

            # macOS normal Finder reveal & non-zero exit -> 500 with redacted stderr.
            with mock.patch.object(server_mod.sys, "platform", "darwin"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch("workbench.server.subprocess.run", return_value=mock.Mock(returncode=0, stderr="")) as m_run:
                ok_mac = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(ok_mac.status_code, 200)
                self.assertTrue(ok_mac.get_json()["opened"])
                self.assertEqual(m_run.call_args[0][0][:4], ["open", "-a", "Finder", "--"])

            with mock.patch.object(server_mod.sys, "platform", "darwin"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch("workbench.server.subprocess.run", return_value=mock.Mock(returncode=1, stderr=f"err {secret} " + "x" * 500)):
                fail_mac = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(fail_mac.status_code, 500)
                self.assertEqual(fail_mac.mimetype, "application/problem+json")
                self.assertEqual(fail_mac.get_json()["code"], "open_folder_failed")
                self.assertNotIn(secret, fail_mac.get_json()["detail"])

            # macOS .app bundle, ancestor .app/Contents, and symlink rejected with 400 open_folder_unsafe_target.
            app_bundle = root / "Evil.app"
            app_bundle.mkdir()
            nested_bundle = app_bundle / "Contents" / "Resources"
            nested_bundle.mkdir(parents=True)
            link_to_app = root / "looks-safe"
            link_to_app.symlink_to(app_bundle)
            link_to_normal = root / "link-normal"
            link_to_normal.symlink_to(out)
            for unsafe_dir in (app_bundle, nested_bundle, link_to_app, link_to_normal):
                rec["output_dir"] = str(unsafe_dir)
                with mock.patch.object(server_mod.sys, "platform", "darwin"), \
                     mock.patch.object(server_mod, "_is_windows", return_value=False):
                    bad_mac = client.post("/api/jobs/job-of/open-folder", headers=headers)
                    self.assertEqual(bad_mac.status_code, 400)
                    self.assertEqual(bad_mac.get_json()["code"], "open_folder_unsafe_target")
            rec["output_dir"] = str(out)

            # Linux headless & xdg-open missing & immediate non-zero exit & async dispatch.
            with mock.patch.object(server_mod.sys, "platform", "linux"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch("workbench.server.shutil.which", return_value=None):
                no_xdg = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(no_xdg.status_code, 400)
                self.assertEqual(no_xdg.get_json()["code"], "open_folder_unavailable")

            with mock.patch.object(server_mod.sys, "platform", "linux"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch("workbench.server.shutil.which", return_value="/usr/bin/xdg-open"), \
                 mock.patch.dict(os.environ, {}, clear=True):
                headless = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(headless.status_code, 400)
                self.assertEqual(headless.get_json()["code"], "open_folder_headless")

            with mock.patch.object(server_mod.sys, "platform", "linux"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch("workbench.server.shutil.which", return_value="/usr/bin/xdg-open"), \
                 mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True), \
                 mock.patch("workbench.server.subprocess.Popen", return_value=mock.Mock(poll=lambda: None, wait=lambda: 0, returncode=None)):
                ok_lin = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(ok_lin.status_code, 200)
                self.assertTrue(ok_lin.get_json()["dispatched"])

            with mock.patch.object(server_mod.sys, "platform", "linux"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch("workbench.server.shutil.which", return_value="/usr/bin/xdg-open"), \
                 mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True), \
                 mock.patch("workbench.server.subprocess.Popen", return_value=mock.Mock(poll=lambda: 1, wait=lambda: 1, returncode=1)):
                fail_lin = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(fail_lin.status_code, 500)
                self.assertEqual(fail_lin.get_json()["code"], "open_folder_failed")

            # Windows UNC rejected & local dir invokes os.startfile.
            rec["output_dir"] = r"\\evil-host\share\dir"
            with mock.patch.object(server_mod, "_is_windows", return_value=True), \
                 mock.patch.object(server_mod.sys, "platform", "win32"), \
                 mock.patch.object(Path, "is_dir", return_value=True), \
                 mock.patch.object(Path, "is_symlink", return_value=False):
                bad_unc = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(bad_unc.status_code, 400)
                self.assertEqual(bad_unc.get_json()["code"], "open_folder_unsafe_target")
            rec["output_dir"] = str(out)
            startfile_mock = mock.Mock()
            with mock.patch.object(server_mod, "_is_windows", return_value=True), \
                 mock.patch.object(server_mod.sys, "platform", "win32"), \
                 mock.patch.object(server_mod.os, "startfile", startfile_mock, create=True):
                ok_win = client.post("/api/jobs/job-of/open-folder", headers=headers)
                self.assertEqual(ok_win.status_code, 200)
                self.assertTrue(ok_win.get_json()["opened"])
                startfile_mock.assert_called_once()

            # Missing output_dir -> 404.
            rec["output_dir"] = str(root / "gone-dir")
            miss_dir = client.post("/api/jobs/job-of/open-folder", headers=headers)
            self.assertEqual(miss_dir.status_code, 404)
            self.assertEqual(miss_dir.get_json()["code"], "job_output_dir_missing")
            rec["output_dir"] = str(out)

            # 3. GET /api/jobs/<id>?include_logs=0 does ZERO .log reads & invalidates summary cache.
            log_file = runner.storage / "jobs" / "job-of.log"
            log_file.write_text("hello log\n", encoding="utf-8")
            with mock.patch.object(runner, "_open_safe_log_fd", side_effect=AssertionError("include_logs=0 must not open .log")):
                g0 = client.get("/api/jobs/job-of?include_logs=0", headers={"Accept-Language": "en"})
            self.assertEqual(g0.status_code, 200)
            self.assertIsNone(g0.get_json()["logs"])
            g1 = client.get("/api/jobs/job-of", headers={"Accept-Language": "en"})
            self.assertEqual(g1.status_code, 200)
            self.assertIn("hello log", g1.get_json()["logs"])

            # 4. GET /api/jobs/<id>/logs validation & streaming.
            bad_off = client.get("/api/jobs/job-of/logs?offset=-1", headers={"Accept-Language": "en"})
            self.assertEqual(bad_off.status_code, 400)
            self.assertEqual(bad_off.get_json()["code"], "invalid_log_offset")
            self.assertEqual(bad_off.get_json()["field"], "offset")
            bad_lim = client.get("/api/jobs/job-of/logs?limit=1", headers={"Accept-Language": "en"})
            self.assertEqual(bad_lim.status_code, 400)
            self.assertEqual(bad_lim.get_json()["field"], "limit")
            ok_log = client.get("/api/jobs/job-of/logs?offset=0&limit=4096", headers={"Accept-Language": "en"})
            self.assertEqual(ok_log.status_code, 200)
            self.assertEqual(ok_log.get_json()["chunk"], "hello log\n")

            # 5. GET /api/jobs/<id>/prefill: missing 404, corrupt 400, recursive projection stripping nested metadata/paths, & 3600.4 round-trip!
            pf_miss = client.get("/api/jobs/job-of/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(pf_miss.status_code, 404)
            self.assertEqual(pf_miss.get_json()["code"], "job_prefill_missing")
            (out / "inputs" / "request.json").write_text("{bad json", encoding="utf-8")
            pf_bad = client.get("/api/jobs/job-of/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(pf_bad.status_code, 400)
            self.assertEqual(pf_bad.get_json()["code"], "job_prefill_corrupt")

            # Film prefill with unknown nested fields, local paths, and 3600.4 cumulative timeline.
            film_out = root / "film-pf"
            (film_out / "inputs").mkdir(parents=True)
            film_req = {
                "kind": "film", "demo": True, "demo_placeholders": True, "frames": "none",
                "optimize_storyboard": False, "output_dir": str(film_out),
                "film": {
                    "title": "Long Timeline", "aspect": "9:16", "speech": "zh",
                    "board": "/Users/alice/secret/board.png",
                    "internal_secret": "/Users/alice/.env",
                    "cast": [{"name": "A", "picture": "/Users/alice/a.png", "look": "coat", "internal_id": "secret"}],
                    "shots": [
                        {"action": "first", "start": 0.0, "end": 3599.9, "nested_junk": "/etc/passwd"},
                        {"action": "second", "start": 3599.9, "end": 3600.4, "line": "现在就跟我一起走。"},
                    ],
                },
            }
            (film_out / "inputs" / "request.json").write_text(json.dumps(film_req, ensure_ascii=False), encoding="utf-8")
            runner.records["film-pf"] = {
                "id": "film-pf", "kind": "film", "demo": True, "output_dir": str(film_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-pf",
            }
            pf_ok = client.get("/api/jobs/film-pf/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(pf_ok.status_code, 200)
            pf_data = pf_ok.get_json()
            self.assertTrue(pf_data["references_omitted"])
            self.assertEqual(pf_data["omitted_reference_count"], 2)  # 1 cast picture + 1 board
            self.assertTrue(pf_data["demo_placeholders"])
            self.assertNotIn("internal_secret", pf_data["film"])
            self.assertNotIn("picture", pf_data["film"]["cast"][0])
            self.assertNotIn("internal_id", pf_data["film"]["cast"][0])
            self.assertNotIn("nested_junk", pf_data["film"]["shots"][0])
            self.assertIs(pf_data["film"]["board"], True)
            self.assertEqual(pf_data["film"]["shots"][1]["start"], 0)
            self.assertEqual(pf_data["film"]["shots"][1]["end"], 0.5)
            # Round-trip prefill -> POST /api/jobs succeeds with 201!
            rt_out = root / "jobs" / "prefill-roundtrip"
            create_payload = {
                "kind": pf_data["kind"],
                "demo": True,
                "demo_placeholders": True,
                "frames": pf_data["frames"],
                "optimize_storyboard": pf_data["optimize_storyboard"],
                "output_dir": str(rt_out),
                "film": pf_data["film"],
                "reference_bindings": {},
            }
            with mock.patch.object(runner, "launch"):
                rt = client.post("/api/jobs", json=create_payload, headers=headers)
            self.assertEqual(rt.status_code, 201, rt.get_json())

            # 6. DELETE /api/jobs/<id> HTTP contract including ?force=1 + literal true.
            (out / "state.json").write_text(json.dumps({"task": "live-task"}), encoding="utf-8")
            d_blk = client.delete("/api/jobs/job-of", headers=headers)
            self.assertEqual(d_blk.status_code, 400)
            self.assertEqual(d_blk.mimetype, "application/problem+json")
            self.assertEqual(d_blk.get_json()["code"], "job_delete_unsettled_tasks")
            self.assertEqual(len(d_blk.get_json()["context"]["blocking_items"]), 1)

            d_str = client.delete("/api/jobs/job-of?force=1", json={"acknowledge_unsettled": "true"}, headers=headers)
            self.assertEqual(d_str.status_code, 400)

            d_ok = client.delete("/api/jobs/job-of?force=1", json={"acknowledge_unsettled": True}, headers=headers)
            self.assertEqual(d_ok.status_code, 200)
            self.assertEqual(d_ok.get_json(), {"deleted": True, "id": "job-of"})
            self.assertTrue(out.is_dir())

    # Value: protects=workbench/server.py ensure_video_runtime drain_only handling of invalid COMFYUI_URL fallback to saved URL and suppression of COLAB_AUTO_START; fails_when=retrieve_only crashes on broken COMFYUI_URL instead of probing saved ComfyUI URL or triggers Colab start_async when saved node is offline; why_new=existing retrieve_only test replaced runner.before_video_launch with a lambda and never invoked server.py ensure_video_runtime; seam=none; no_claim=live ComfyUI or Colab process startup (mocked probe_comfyui and start_async; unit only)
    def test_ensure_video_runtime_drain_only_invalid_url_fallback_and_no_colab_auto_start(self):
        from h3ref import colab_runtime
        from workbench.server import create_app

        def _seed_comfy_job(root_dir: Path, runner_obj, job_id: str, op_id: str, saved_url: str):
            script = _sample_film(root_dir, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            out_dir = root_dir / job_id
            (out_dir / "inputs").mkdir(parents=True)
            (out_dir / "frames").mkdir(parents=True)
            for seg_obj in film.plan(script["shots"]):
                for pic_obj in film.refs(script, seg_obj, "shot"):
                    if pic_obj["kind"] == "frame":
                        (out_dir / "frames" / f"s{seg_obj['idx'] + 1}-{pic_obj['shot'] + 1}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out_dir / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_dir / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "output_dir": str(out_dir), "lang": "en",
                "frames": "shot", "operation": "pipeline", "film": script,
            }), encoding="utf-8")
            (out_dir / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {
                        "task": "comfy-paid-1",
                        "provider": "comfyui",
                        "comfyui_url": saved_url,
                        "comfyui_key_fp": comfy.key_fingerprint("testkey"),
                    }
                },
            }), encoding="utf-8")
            rec = {
                "id": job_id, "kind": "film", "demo": False, "output_dir": str(out_dir),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": op_id,
            }
            runner_obj.records[job_id] = rec
            runner_obj.save(rec)
            rev_ver = runner_obj.snapshot(job_id, include_logs=False)["review"]["version"]
            (out_dir / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_ver, "dirty_segments": []}), encoding="utf-8"
            )
            return out_dir

        saved_url = "https://saved-drain.trycloudflare.com"
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

        # 1. Invalid global COMFYUI_URL during drain_only falls back to saved URL probe and launches retrieve_only.
        with tempfile.TemporaryDirectory() as tmp1:
            root1 = Path(tmp1)
            app1, client1, _ = self._make_app(root1)
            runner1 = app1.extensions["jobs"]
            _seed_comfy_job(root1, runner1, "drain-bad-url", "op-dp1", saved_url)
            runner1.env_provider = lambda: {
                "VIDEO_PROVIDER": "comfyui",
                "COMFYUI_URL": "not-a-valid-url",
                "COMFYUI_API_KEY": "testkey",
            }
            probed_envs = []

            def fake_probe_online(p_env):
                probed_envs.append(dict(p_env))
                return {"online": True, "configured": True, "nodes": [{"url": saved_url, "online": True}]}

            with mock.patch.object(colab_runtime, "probe_comfyui", side_effect=fake_probe_online), \
                 mock.patch.object(runner1, "launch") as m_launch:
                resp1 = client1.post(
                    "/api/jobs/drain-bad-url/resume",
                    json={"intent": "retrieve_only", "operation_id": "op-dp1"},
                    headers=headers,
                )
            self.assertEqual(resp1.status_code, 200, resp1.get_json())
            m_launch.assert_called_once()
            self.assertEqual(len(probed_envs), 1)
            self.assertEqual(probed_envs[0]["COMFYUI_URL"], saved_url)
            self.assertEqual(probed_envs[0]["COMFYUI_PRESET"], "")

        # 2. Offline saved ComfyUI endpoint with COLAB_AUTO_START=1 must NOT trigger Colab start_async in retrieve_only.
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            env_file = root2 / ".env"
            env_file.write_text(
                f"VIDEO_PROVIDER=comfyui\nCOMFYUI_URL={saved_url}\nCOMFYUI_API_KEY=test-comfy-key-123456\nCOLAB_AUTO_START=1\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                app2 = create_app(root2 / ".workbench", env_file)
            self.addCleanup(app2.extensions["jobs"].close)
            runner2 = app2.extensions["jobs"]
            runtime2 = app2.extensions["colab_runtime"]
            _seed_comfy_job(root2, runner2, "drain-no-autostart", "op-dp2", saved_url)
            client2 = app2.test_client()

            with mock.patch.object(colab_runtime, "probe_comfyui", return_value={"online": False, "configured": True, "nodes": []}), \
                 mock.patch.object(colab_runtime, "find_colab_bin", return_value="/usr/local/bin/colab"), \
                 mock.patch.object(runtime2, "start_async", side_effect=AssertionError("must not auto-start Colab on retrieve_only")):
                resp2 = client2.post(
                    "/api/jobs/drain-no-autostart/resume",
                    json={"intent": "retrieve_only", "operation_id": "op-dp2"},
                    headers=headers,
                )
            self.assertEqual(resp2.status_code, 400)
            self.assertEqual(resp2.mimetype, "application/problem+json")
            self.assertEqual(resp2.get_json()["code"], "comfy_offline")

    # Value: protects=workbench/server.py unexpected 500 RFC 9457 handler (job_control_internal), _write_correlation_trace routing to job log vs server.log without secret leakage, _redact_recursive nested scrubbing, and open_job_folder TimeoutExpired/OSError 500 handling; fails_when=unhandled exceptions on job-control routes return plain JSON or leak secrets in HTTP body/trace logs, or open-folder crashes unhandled on subprocess timeout; why_new=ManagementRoutesAndContractsTest covers 400/404/405/409/415/202 and stop cleanup 500, never triggering job_control_internal, open_job_folder TimeoutExpired, or nested _redact_recursive; seam=none; no_claim=real OS Finder hang (simulated via mocked subprocess.run TimeoutExpired)
    def test_job_problem_unexpected_500_correlation_trace_redaction_and_open_folder_timeout(self):
        import subprocess
        from workbench import server as server_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            secret = "demo-key-aaaaaaaaaaaa"
            runner.remember_secrets({"LLM_API_KEY": secret})
            out = root / f"folder-{secret}"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "err500", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-500",
            }
            runner.records["err500"] = rec
            runner.save(rec)

            # 1. Unexpected exception on /api/jobs/<id>/pause -> RFC 9457 500 job_control_internal + <job>.log correlation trace (no secret).
            with mock.patch.object(runner, "pause", side_effect=RuntimeError(f"boom {secret}")):
                r_pause = client.post("/api/jobs/err500/pause", headers=headers)
            self.assertEqual(r_pause.status_code, 500)
            self.assertEqual(r_pause.mimetype, "application/problem+json")
            p_body = r_pause.get_json()
            self.assertEqual(p_body["code"], "job_control_internal")
            self.assertTrue(p_body.get("instance"))
            self.assertEqual(p_body["recovery"], {"action": "ask_human", "side_effects": "unknown", "max_retries": 0})
            self.assertNotIn(secret, r_pause.get_data(as_text=True))
            job_log_text = (runner.storage / "jobs" / "err500.log").read_text(encoding="utf-8")
            self.assertIn(f"correlation={p_body['instance']}", job_log_text)
            self.assertIn("error=RuntimeError", job_log_text)
            self.assertNotIn(secret, job_log_text)

            # 2. Unexpected exception on /api/config -> RFC 9457 500 job_control_internal + server.log trace (no secret).
            with mock.patch.object(server_mod, "save_env", side_effect=RuntimeError(f"disk full {secret}")):
                r_cfg = client.post("/api/config", json={"VIDEO_PROVIDER": "runninghub", "persist": True}, headers=headers)
            self.assertEqual(r_cfg.status_code, 500)
            self.assertEqual(r_cfg.mimetype, "application/problem+json")
            c_body = r_cfg.get_json()
            self.assertEqual(c_body["code"], "job_control_internal")
            self.assertTrue(c_body.get("instance"))
            self.assertNotIn(secret, r_cfg.get_data(as_text=True))
            srv_log_text = (runner.storage / "server.log").read_text(encoding="utf-8")
            self.assertIn(f"correlation={c_body['instance']}", srv_log_text)
            self.assertIn("endpoint=configure", srv_log_text)
            self.assertNotIn(secret, srv_log_text)

            # 3. open-folder subprocess.TimeoutExpired -> RFC 9457 500 open_folder_failed + nested _redact_recursive on context.path.
            with mock.patch.object(server_mod.sys, "platform", "darwin"), \
                 mock.patch.object(server_mod, "_is_windows", return_value=False), \
                 mock.patch(
                     "workbench.server.subprocess.run",
                     side_effect=subprocess.TimeoutExpired(cmd=["open", "-a", "Finder", "--", str(out)], timeout=5),
                 ):
                r_to = client.post("/api/jobs/err500/open-folder", headers=headers)
            self.assertEqual(r_to.status_code, 500)
            self.assertEqual(r_to.mimetype, "application/problem+json")
            to_body = r_to.get_json()
            self.assertEqual(to_body["code"], "open_folder_failed")
            self.assertTrue(to_body.get("instance"))
            self.assertEqual(to_body["recovery"], {"action": "ask_human", "side_effects": "none"})
            self.assertNotIn(secret, r_to.get_data(as_text=True))
            self.assertIn("[REDACTED]", to_body["context"]["path"])
            job_log_after = (runner.storage / "jobs" / "err500.log").read_text(encoding="utf-8")
            self.assertIn(f"correlation={to_body['instance']}", job_log_after)
            self.assertIn("error=TimeoutExpired", job_log_after)
            self.assertNotIn(secret, job_log_after)


class DowngradeAndWindowsPackageTest(unittest.TestCase):
    """ENG-H8 & ENG2-H5: Lock-safe offline downgrade script + prior-reader compatibility + extracted Windows ZIP."""

    def _seed_jobs(self, root: Path, storage: Path):
        (storage / "jobs").mkdir(parents=True, exist_ok=True)
        fixtures = [
            ("stopped-film", "film", "stopped", {"frames": {"s1-1": {"file": "frames/s1-1.png", "cny": 0.1}}, "segs": {"0": {"task": "paid-seg-1", "submitted": 1.0}}}),
            ("paused-film", "film", "paused", {"frames": {"s1-1": {"file": "frames/s1-1.png", "cny": 0.1}}, "segs": {}}),
            ("stopped-one", "one", "stopped", {"task": "paid-one-1", "h3": "h3 text"}),
        ]
        state_bytes = {}
        for jid, kind, status, st_data in fixtures:
            out = root / jid
            (out / "inputs").mkdir(parents=True, exist_ok=True)
            st_path = out / "state.json"
            raw = json.dumps(st_data, ensure_ascii=False, indent=2)
            st_path.write_text(raw, encoding="utf-8")
            state_bytes[jid] = st_path.read_bytes()
            rec = {
                "id": jid, "kind": kind, "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": status, "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": f"op-{jid}",
            }
            (storage / "jobs" / f"{jid}.json").write_text(json.dumps(rec, indent=2), encoding="utf-8")
        return state_bytes

    def test_prepare_downgrade_converts_quiescent_preserves_state_and_refuses_unsafe_states(self):
        import subprocess
        from workbench.instance import single_instance

        script = ROOT / "scripts" / "prepare_downgrade.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            state_bytes = self._seed_jobs(root, storage)

            # 1. Refuses while single_instance lock is held by a running workbench server.
            with single_instance(storage):
                locked_res = subprocess.run(
                    [sys.executable, str(script), "--storage", str(storage)],
                    capture_output=True, text=True, check=False,
                )
            self.assertNotEqual(locked_res.returncode, 0)

            # 2. Refuses if any job has an errorless task_pending frame (prior frames.py:77 cannot recover it).
            errless_out = root / "errless-film"
            (errless_out / "inputs").mkdir(parents=True)
            (errless_out / "state.json").write_text(
                json.dumps({"frames": {"s1-1": {"task": "t-errorless", "error": None, "file": None}}, "segs": {}}),
                encoding="utf-8",
            )
            errless_rec = {
                "id": "errless-film", "kind": "film", "demo": False, "output_dir": str(errless_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-el",
            }
            (storage / "jobs" / "errless-film.json").write_text(json.dumps(errless_rec), encoding="utf-8")
            refused = subprocess.run(
                [sys.executable, str(script), "--storage", str(storage)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(refused.returncode, 0)
            # Zero partial mutations on refusal!
            self.assertEqual(json.loads((storage / "jobs" / "stopped-one.json").read_text())["status"], "stopped")
            (storage / "jobs" / "errless-film.json").unlink()

            # 3. Clean conversion: converts all 3 quiescent jobs to interrupted, leaves state.json untouched, idempotent on re-run.
            ok1 = subprocess.run(
                [sys.executable, str(script), "--storage", str(storage)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok1.returncode, 0, ok1.stdout + ok1.stderr)
            for jid, expected_bytes in state_bytes.items():
                converted = json.loads((storage / "jobs" / f"{jid}.json").read_text(encoding="utf-8"))
                # Prior release resume gate accepts ("failed", "interrupted").
                self.assertIn(converted["status"], ("failed", "interrupted"))
                self.assertEqual((root / jid / "state.json").read_bytes(), expected_bytes)

            ok2 = subprocess.run(
                [sys.executable, str(script), "--storage", str(storage)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok2.returncode, 0, ok2.stdout + ok2.stderr)

    def test_windows_zip_contains_and_executes_prepare_downgrade_standalone(self):
        import subprocess
        import zipfile
        from scripts import package_windows

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            zip_path = tmp_path / "bundle.zip"
            package_windows.build_package(ROOT, zip_path)
            extract_dir = tmp_path / "extracted"
            with zipfile.ZipFile(zip_path) as zf:
                names = set(zf.namelist())
                self.assertIn("h3-ref-video/scripts/prepare_downgrade.py", names)
                zf.extractall(extract_dir)
            bundle_root = extract_dir / "h3-ref-video"
            storage = tmp_path / "win-storage"
            self._seed_jobs(tmp_path / "win-jobs", storage)
            proc = subprocess.run(
                [sys.executable, str(bundle_root / "scripts" / "prepare_downgrade.py"), "--storage", str(storage)],
                cwd=str(bundle_root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for jid in ("stopped-film", "paused-film", "stopped-one"):
                rec = json.loads((storage / "jobs" / f"{jid}.json").read_text(encoding="utf-8"))
                self.assertEqual(rec["status"], "interrupted")

    # Value: protects=scripts/prepare_downgrade.py blocks errorless pending inputs/frame-edit.json tasks and leaves disk untouched under --dry-run; fails_when=_find_errorless_pending_frames ignores unapplied frame-edit.json tasks or --dry-run mutates job records on disk; why_new=prior downgrade tests only seed pending tasks in state.json and never assert --dry-run CLI leaves job JSON unchanged; seam=none; no_claim=real Windows single-instance lock contention across processes (runs scripts/prepare_downgrade.py subprocess on temp storage)
    def test_prepare_downgrade_blocks_errorless_frame_edit_and_dry_run_leaves_disk_unchanged(self):
        import subprocess

        script = ROOT / "scripts" / "prepare_downgrade.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            self._seed_jobs(root, storage)

            # 1. Errorless unapplied inputs/frame-edit.json pending task blocks downgrade even when state.json has no pending frames.
            fe_out = root / "fe-pending-film"
            (fe_out / "inputs").mkdir(parents=True)
            (fe_out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            fe_path = fe_out / "inputs" / "frame-edit.json"
            fe_path.write_text(
                json.dumps({"key": "s1-2", "task": "t-fe-paid", "applied": False, "downloaded": False}),
                encoding="utf-8",
            )
            (storage / "jobs" / "fe-pending.json").write_text(
                json.dumps({
                    "id": "fe-pending", "kind": "film", "demo": False, "output_dir": str(fe_out),
                    "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                    "lang": "en", "operation": "frame", "operation_id": "op-fe",
                    "has_unsettled_tasks": True, "state_unreadable": False,
                }),
                encoding="utf-8",
            )

            blocked = subprocess.run(
                [sys.executable, str(script), "--storage", str(storage)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
            self.assertIn("inputs/frame-edit.json:s1-2 (task=t-fe-paid)", blocked.stderr)
            self.assertEqual(json.loads((storage / "jobs" / "stopped-one.json").read_text(encoding="utf-8"))["status"], "stopped")
            self.assertEqual(json.loads((storage / "jobs" / "paused-film.json").read_text(encoding="utf-8"))["status"], "paused")

            # 2. Once frame-edit task is settled (downloaded=True), --dry-run exits 0 and modifies zero job files on disk.
            fe_path.write_text(
                json.dumps({"key": "s1-2", "task": "t-fe-paid", "applied": False, "downloaded": True}),
                encoding="utf-8",
            )
            before_snapshots = {
                p.name: p.read_bytes() for p in sorted((storage / "jobs").glob("*.json"))
            }
            dry = subprocess.run(
                [sys.executable, str(script), "--storage", str(storage), "--dry-run"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("Would convert 4 job record(s)", dry.stdout)
            after_snapshots = {
                p.name: p.read_bytes() for p in sorted((storage / "jobs").glob("*.json"))
            }
            self.assertEqual(after_snapshots, before_snapshots)


class ReviewFixesRegressionTest(unittest.TestCase):
    """Regressions for whole-branch review Critical #1, Important #1-#3, and Minor #1-#5."""

    def test_one_retrieve_only_routes_to_cli_and_enforces_drain_only(self):
        import importlib.util
        from h3ref import control
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "one-drain"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "prompt.txt").write_text("draw something", encoding="utf-8")
            req = {
                "kind": "one", "demo": False, "output_dir": str(out), "lang": "en",
                "prompt": "draw something", "seconds": 5, "aspect": "9:16",
                "images": [], "operation": "pipeline", "drain_only": True,
            }
            cmd = jobs.command(req, ROOT)
            self.assertIn("h3ref.py", cmd[2])
            self.assertNotIn("workbench.storyboard", cmd)

            spec = importlib.util.spec_from_file_location("h3ref_cli_drain", ROOT / "h3ref.py")
            cli = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli)

            # 1. H3_DRAIN_ONLY=1 with NO task raises JobPaused before rewrite/upload/submit.
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            args = mock.MagicMock(out=str(out), prompt=str(out / "inputs" / "prompt.txt"), image=[], seconds=5, aspect="9:16", seed=None, check=False)
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(cli.rewrite, "rewrite", side_effect=AssertionError("must not rewrite")), \
                 mock.patch.object(cli.rh, "submit_with_retry", side_effect=AssertionError("must not submit")):
                with self.assertRaises(control.JobPaused):
                    cli.cmd_one(args)

            # 2. H3_DRAIN_ONLY=1 WITH accepted task retrieves clip with zero rewrite/submit.
            (out / "state.json").write_text(json.dumps({"task": "rh-paid-1", "provider": "runninghub"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(cli.rewrite, "rewrite", side_effect=AssertionError("must not rewrite")), \
                 mock.patch.object(cli.rh, "submit_with_retry", side_effect=AssertionError("must not submit")), \
                 mock.patch.object(cli.rh, "poll", return_value={"state": "done", "url": "offline://c", "cny": 0.13, "run_seconds": 5.0}), \
                 mock.patch.object(cli.http, "download", side_effect=lambda u, p: p.write_bytes(b"mp4")), \
                 mock.patch.object(cli.media, "duration", return_value=5.0), \
                 mock.patch.object(cli.config, "SUBTITLE_CHECKS_ENABLED", False):
                cli.cmd_one(args)
            self.assertTrue((out / "clip.mp4").is_file())
            self.assertEqual(json.loads((out / "state.json").read_text())["cny"], 0.13)

    def test_crash_recovery_refreshes_settled_summary_fields_instead_of_stale_zeros(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            out = root / "crashed-film"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "frames" / "s1-1.png").write_bytes(b"png")
            (out / "state.json").write_text(
                json.dumps({"frames": {"s1-1": {"file": str(out / "frames" / "s1-1.png"), "cny": 0.25}}, "segs": {"0": {"task": "paid-live", "submitted": 1.0}}}),
                encoding="utf-8",
            )
            (storage / "jobs").mkdir(parents=True)
            # Simulate a job created by Jobs.create() that crashed while running.
            rec = {
                "id": "crash-1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-c1",
                "title": "Crash Test", "frames_total": 2, "clips_total": 1,
                "progress_summary": {"frames": 0, "frames_total": 2, "clips": 0, "clips_total": 1},
                "cost_cny": 0.0, "has_unsettled_tasks": False, "state_unreadable": False,
            }
            (storage / "jobs" / "crash-1.json").write_text(json.dumps(rec), encoding="utf-8")
            runner = jobs.Jobs(root, storage)
            self.addCleanup(runner.close)
            rows = runner.summaries()
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["has_unsettled_tasks"])
            self.assertEqual(rows[0]["cost_cny"], 0.25)
            self.assertEqual(rows[0]["progress"]["frames"], 1)

    @unittest.skipIf(os.name == "nt", "POSIX recycled-PID non-lockout test")
    def test_posix_unlocked_worker_lock_never_false_locks_on_recycled_pid(self):
        import subprocess
        from workbench import jobs

        # Invalid PIDs never call os.kill.
        with mock.patch.object(jobs.os, "kill", side_effect=AssertionError("must not kill")):
            for bad_pid in (None, False, True, 0, -1, "123"):
                self.assertFalse(jobs.process_alive(bad_pid))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            out = root / "recycled-out"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "worker.lock").write_bytes(b"")  # Unlocked worker.lock proves worker exited!
            (storage / "jobs").mkdir(parents=True)
            rec = {
                "id": "recycled-1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "lang": "en", "operation": "pipeline", "operation_id": "op-rc",
                "pid": 42424, "cleanup_failed": True,
            }
            (storage / "jobs" / "recycled-1.json").write_text(json.dumps(rec), encoding="utf-8")

            with mock.patch.object(jobs, "process_alive", return_value=True):
                runner = jobs.Jobs(root, storage)
                self.addCleanup(runner.close)
                self.assertFalse(runner.records["recycled-1"].get("cleanup_failed"))
                self.assertNotIn("pid", runner.records["recycled-1"])
                runner.available()

            # prepare_downgrade.py also respects unlocked worker.lock on POSIX even if pid was recycled to os.getpid()!
            rec2 = {
                "id": "recycled-2", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-rc2",
                "pid": os.getpid(),
            }
            (storage / "jobs" / "recycled-2.json").write_text(json.dumps(rec2), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "prepare_downgrade.py"), "--storage", str(storage)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads((storage / "jobs" / "recycled-2.json").read_text())["status"], "interrupted")

    def test_drain_only_enforced_in_segment_and_frame_regenerate_and_minor_defenses(self):
        from h3ref import control
        from workbench import jobs, references, segments, storyboard
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. storyboard.regenerate refuses fresh submit when drain_only=True and no accepted task.
            f_out = root / "f-drain"
            (f_out / "inputs").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            (f_out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            f_req = {
                "kind": "film", "demo": False, "output_dir": str(f_out), "lang": "en",
                "frames": "shot", "operation": "frame", "film": script, "drain_only": True,
            }
            (f_out / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "p", "revision": "r1", "task": None, "applied": False,
                "character_reference_paths": [], "reference_paths": [],
            }), encoding="utf-8")
            with mock.patch.object(frames, "draw", side_effect=AssertionError("must not draw")):
                with self.assertRaises(control.JobPaused):
                    storyboard.regenerate(f_req)

            # 2. segments.regenerate refuses fresh submit when drain_only=True and no accepted staged task.
            s_out = root / "s-drain"
            (s_out / "inputs").mkdir(parents=True)
            (s_out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            s_req = {
                "kind": "film", "demo": False, "output_dir": str(s_out), "lang": "en",
                "frames": "shot", "operation": "segment", "segment": 1, "segment_revision": "rev-d",
                "film": script, "drain_only": True,
            }
            (s_out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev-d", "version": None, "prompt": "new zh",
                "prompt_format": "source", "source_version": "sv1", "reference_version": "rv1",
                "previous": {}, "applied": False, "generated": False,
            }), encoding="utf-8")
            with mock.patch.object(rewrite, "rewrite", side_effect=AssertionError("must not rewrite")), \
                 mock.patch.object(film, "gen_segment", side_effect=AssertionError("must not generate")):
                with self.assertRaises(control.JobPaused):
                    segments.regenerate(s_req)

            # 3. Minor defenses: empty output_dir in open-folder -> 404; dir at <id>.log -> 400; NaN seconds in prefill.
            pf = references.project_prefill({"kind": "one", "demo": True, "prompt": "hi", "seconds": float("nan"), "aspect": "9:16"})
            self.assertEqual(pf["seconds"], 12)

            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                app = create_app(root / ".wb", root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            runner.records["empty-dir"] = {
                "id": "empty-dir", "kind": "one", "demo": True, "output_dir": "",
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline",
            }
            (runner.storage / "jobs" / "empty-dir.log").mkdir(parents=True)
            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            of_empty = client.post("/api/jobs/empty-dir/open-folder", headers=headers)
            self.assertEqual(of_empty.status_code, 404)
            self.assertEqual(of_empty.get_json()["code"], "job_output_dir_missing")
            log_dir = client.get("/api/jobs/empty-dir/logs", headers={"Accept-Language": "en"})
            self.assertEqual(log_dir.status_code, 400)
            self.assertEqual(log_dir.get_json()["code"], "job_log_unsafe")

    def test_review_regressions_cleanup_failed_killpg_windows_job_and_paused_orphan(self):
        from workbench import jobs

        # 1. process_alive fails closed on PermissionError (returns True, not False).
        if os.name != "nt":
            with mock.patch.object(jobs.os, "kill", side_effect=PermissionError("EPERM")):
                self.assertTrue(jobs.process_alive(12345))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "worker.lock").write_bytes(b"")
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            # 2. POSIX cleanup_failed stays locked while process group is alive even if worker.lock is unlocked.
            if os.name != "nt":
                rec = {
                    "id": "pg-alive", "kind": "one", "demo": False, "output_dir": str(out),
                    "created_at": "2026-11-26T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                    "pid": 54321, "cleanup_failed": True, "lang": "en", "operation": "pipeline",
                }
                runner.records["pg-alive"] = rec
                with mock.patch.object(jobs, "_posix_group_alive", return_value=True):
                    with self.assertRaises(jobs.InputError):
                        runner.available()
                    self.assertTrue(rec["cleanup_failed"])
                with mock.patch.object(jobs, "_posix_group_alive", return_value=False):
                    runner.available()
                    self.assertFalse(rec["cleanup_failed"])
                    self.assertTrue(rec.get("cleanup_resolved"))

                # 3. Paused job with live worker.lock blocks available().
                p_rec = {
                    "id": "p-lock", "kind": "one", "demo": False, "output_dir": str(out),
                    "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                    "lang": "en", "operation": "pipeline",
                }
                runner.records["p-lock"] = p_rec
                with mock.patch.object(jobs, "worker_locked", return_value=True):
                    with self.assertRaises(jobs.InputError):
                        runner.available()
                runner.records.pop("p-lock")

            # 4. Windows cleanup_failed keeps WindowsJob handle alive & checks has_active_processes() even after leader exits.
            w_rec = {
                "id": "win-desc", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "pid": 61234, "cleanup_failed": True, "lang": "en", "operation": "pipeline",
            }
            fake_wjob = mock.Mock(handle=99)
            fake_wjob.has_active_processes.return_value = True
            runner.records["win-desc"] = w_rec
            runner._uncleaned_children["win-desc"] = mock.Mock(pid=61234, windows_job=fake_wjob)
            with mock.patch.object(jobs.os, "name", "nt"), \
                 mock.patch.object(jobs, "process_alive", return_value=False):
                with self.assertRaises(jobs.InputError):
                    runner.available()
                fake_wjob.close_handle.assert_not_called()
            fake_wjob.has_active_processes.return_value = False
            with mock.patch.object(jobs.os, "name", "nt"), \
                 mock.patch.object(jobs, "process_alive", return_value=False):
                runner.available()
            fake_wjob.close_handle.assert_called_once()
            self.assertNotIn("win-desc", runner._uncleaned_children)
            self.assertFalse(w_rec["cleanup_failed"])

    def test_review_regressions_retrieve_only_preflight_and_drain_only_create(self):
        from workbench import jobs
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                app = create_app(root / ".wb", root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]

            # 1. Jobs.create strips client-supplied drain_only=True.
            out_c = root / "create-job"
            with mock.patch.object(runner, "launch"):
                snap = runner.create(
                    {"kind": "one", "demo": True, "prompt": "hi", "seconds": 5, "aspect": "9:16",
                     "output_dir": str(out_c), "drain_only": True},
                    {"PATH": os.environ.get("PATH", "")},
                    "en",
                )
            saved_c = json.loads((out_c / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertNotIn("drain_only", saved_c)
            runner.records[snap["id"]]["status"] = "succeeded"

            # 2. Film frames retrieve_only with s1-1 task_pending & s1-2 unsubmitted does NOT require GEMINI_API_KEY.
            script = _sample_film(root, shots=2)
            f_out = root / "film-ret"
            (f_out / "inputs").mkdir(parents=True)
            (f_out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (f_out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "output_dir": str(f_out), "lang": "en",
                "frames": "shot", "operation": "frames", "film": script,
            }), encoding="utf-8")
            (f_out / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"task": "t-apimart-1", "prompt": "p1"}},
                "segs": {},
            }), encoding="utf-8")
            runner.records["ret-frames"] = {
                "id": "ret-frames", "kind": "film", "demo": False, "output_dir": str(f_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-rf",
            }
            runner.save(runner.records["ret-frames"])
            # Only APIMART_API_KEY is set; GEMINI_API_KEY is absent (would fail if unsubmitted s1-2 wasn't skipped).
            runner.env_provider = None
            with mock.patch.object(runner, "launch") as m_launch:
                res = runner.resume(
                    "ret-frames",
                    {"APIMART_API_KEY": "ak-test-1234567890", "VIDEO_PROVIDER": "comfyui", "COMFYUI_URLS": "http://127.0.0.1:8188"},
                    intent="retrieve_only",
                    operation_id="op-rf",
                )
            self.assertEqual(res["status"], "queued")
            m_launch.assert_called_once()
            self.assertTrue(json.loads((f_out / "inputs" / "request.json").read_text(encoding="utf-8")).get("drain_only"))
            runner.records["ret-frames"]["status"] = "paused"

            # 3. Pipeline retrieve_only with seg 1 RunningHub task_pending & seg 2 submission_unknown
            #    skips LLM/ComfyUI preflight and skips Colab auto-start!
            script2 = _sample_film(root, shots=4)
            for idx, s in enumerate(script2["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            p_out = root / "pipe-ret"
            (p_out / "inputs").mkdir(parents=True)
            (p_out / "frames").mkdir(parents=True)
            for shot_i in range(1, 5):
                seg_i = 1 if shot_i <= 2 else 2
                (p_out / "frames" / f"s{seg_i}-{shot_i}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (p_out / "inputs" / "film.json").write_text(json.dumps(script2), encoding="utf-8")
            (p_out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "output_dir": str(p_out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "film": script2,
            }), encoding="utf-8")
            (p_out / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": "v1", "dirty_segments": []}), encoding="utf-8")
            (p_out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"task": "rh-task-1", "provider": "runninghub"},
                    "1": {"submission_unknown": True, "provider": "comfyui"},
                },
            }), encoding="utf-8")
            runner.records["ret-pipe"] = {
                "id": "ret-pipe", "kind": "film", "demo": False, "output_dir": str(p_out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-rp",
            }
            runner.save(runner.records["ret-pipe"])
            auto_start_spy = mock.Mock()
            runner.before_video_launch = lambda req, env: auto_start_spy(req) if not req.get("drain_only") else None
            with mock.patch.object(runner, "launch") as m_launch2:
                res_p = runner.resume(
                    "ret-pipe",
                    {"RUNNINGHUB_API_KEY": "rh-key-1234567890", "VIDEO_PROVIDER": "comfyui", "COMFYUI_URLS": "http://127.0.0.1:8188"},
                    intent="retrieve_only",
                    operation_id="op-rp",
                )
            self.assertEqual(res_p["status"], "queued")
            m_launch2.assert_called_once()
            auto_start_spy.assert_not_called()

    def test_review_regressions_logs_corrupt_state_delete_downgrade_and_colab(self):
        from h3ref import colab_runtime
        from workbench import jobs
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                app = create_app(root / ".wb", root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

            # 1. Symlink <id>.log blocked in snapshot(include_logs=True) and ignored in append_job_log().
            out = root / "log-safe"
            (out / "inputs").mkdir(parents=True)
            victim = root / "victim.txt"
            victim.write_text("SECRET_VICTIM\n", encoding="utf-8")
            rec = {
                "id": "sym-log", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-sl",
            }
            runner.records["sym-log"] = rec
            runner.save(rec)
            (runner.storage / "jobs" / "sym-log.log").symlink_to(victim)
            with self.assertRaises(jobs.JobLogUnsafeError):
                runner.snapshot("sym-log", include_logs=True)
            runner.append_job_log("sym-log", "injected line\n", record=rec)
            self.assertEqual(victim.read_text(encoding="utf-8"), "SECRET_VICTIM\n")

            # 2. Late append_job_log after delete does not recreate <id>.log or leak _log_trackers.
            (runner.storage / "jobs" / "sym-log.log").unlink()
            runner.delete("sym-log")
            runner.append_job_log("sym-log", "late stdout\n", record=rec)
            self.assertFalse((runner.storage / "jobs" / "sym-log.log").exists())
            self.assertNotIn("sym-log", runner._log_trackers)

            # 3. read_log_chunk mid-line realignment preserves following short line intact (no false truncation).
            rec2 = {
                "id": "log-align", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-la",
            }
            runner.records["log-align"] = rec2
            runner.save(rec2)
            # Line 1: 15 bytes, Line 2: 18 bytes (<= limit=20), Line 3: 6 bytes.
            (runner.storage / "jobs" / "log-align.log").write_bytes(
                b"0123456789abcd\nSECOND_SHORT_LINE\nthird\n"
            )
            c1 = runner.read_log_chunk("log-align", offset=5, limit=20)
            self.assertEqual(c1["chunk"], "56789abcd\n")
            self.assertTrue(c1["truncated"])
            c2 = runner.read_log_chunk("log-align", offset=c1["next_offset"], limit=20, generation=c1["generation"])
            self.assertEqual(c2["chunk"], "SECOND_SHORT_LINE\n")
            self.assertNotIn("truncated", c2["chunk"])

            # 4. Corrupt state.json non-dict/NaN does not 500 in snapshot or summaries; sets state_unreadable=True.
            (out / "state.json").write_text(json.dumps({"cny": "not-a-num", "run_s": float("inf")}), encoding="utf-8")
            snap_bad = runner.snapshot("log-align")
            self.assertTrue(snap_bad["state_unreadable"])
            self.assertEqual(snap_bad["cost"]["video_cny"], 0.0)
            summary_bad = runner._compute_disk_summary(rec2)
            self.assertTrue(summary_bad["state_unreadable"])

            # 5. Invalid UTF-8 request.json in /prefill returns 400 job_prefill_corrupt (not 500).
            (out / "inputs" / "request.json").write_bytes(b"\xff\xfe\xfd")
            pf_resp = client.get("/api/jobs/log-align/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(pf_resp.status_code, 400)
            self.assertEqual(pf_resp.get_json()["code"], "job_prefill_corrupt")

            # 6. Downloaded-but-unpublished staged segment blocks delete().
            seg_out = root / "seg-unpub"
            (seg_out / "inputs" / "segment-rev1").mkdir(parents=True)
            (seg_out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (seg_out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "generated": False, "publishing": False,
            }), encoding="utf-8")
            (seg_out / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({
                "segs": {"0": {"file": str(seg_out / "inputs" / "segment-rev1" / "clips" / "seg1.mp4"), "cny": 1.2}},
            }), encoding="utf-8")
            blocking_unpub, _ = jobs.unsettled_tasks(seg_out, "film")
            self.assertTrue(any(b["kind"] == "segment_edit" and b["state"] == "generated" for b in blocking_unpub))

            # 7. Offline/missing output_dir with persisted has_unsettled_tasks blocks delete() unless forced+ack.
            offline_rec = {
                "id": "off-1", "kind": "film", "demo": False, "output_dir": str(root / "unmounted-disk"),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-off",
                "has_unsettled_tasks": True,
            }
            runner.records["off-1"] = offline_rec
            runner.save(offline_rec)
            with self.assertRaises(jobs.DeleteBlockedError):
                runner.delete("off-1")
            # prepare_downgrade also refuses offline paused film job!
            dg_proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "prepare_downgrade.py"), "--storage", str(runner.storage)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(dg_proc.returncode, 1)
            self.assertIn("off-1", dg_proc.stdout + dg_proc.stderr)
            runner.delete("off-1", force=True, acknowledge_unsettled=True)

            # 8. Colab _BoundedTextCollector pins TUNNEL READY line across mid-stream truncation.
            col = colab_runtime._BoundedTextCollector(max_bytes=2048)
            col.append("h" * 1100 + "\n")
            col.append("[start_colab] TUNNEL READY (AUTH PROTECTED): https://example.trycloudflare.com\n")
            col.append("t" * 2000 + "\n")
            self.assertEqual(
                colab_runtime.parse_tunnel_ready_url(col.text()),
                "https://example.trycloudflare.com",
            )

            # 9. stop(A) TOCTOU guard: if snapshot returns op-B, stop(A) falls back to op-A outcome.
            rec_race = {
                "id": "race-stop", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-A",
            }
            runner.records["race-stop"] = rec_race
            runner.save(rec_race)
            rs_a = jobs.RunState("op-A")
            rs_a.outcome = jobs.RunOutcome("race-stop", "stopped", "op-A")
            rs_a.event.set()
            runner._run_states["race-stop"] = rs_a
            with mock.patch.object(runner, "snapshot", return_value={"id": "race-stop", "status": "running", "operation_id": "op-B"}):
                st_code, st_body = runner.stop("race-stop", operation_id="op-A", wait_seconds=0.1)
            self.assertEqual(st_code, 200)
            self.assertEqual(st_body["operation_id"], "op-A")
            self.assertEqual(st_body["status"], "stopped")

    def test_cycle2_review_regressions_overflow_unc_pause_log_and_drain_only_edges(self):
        from h3ref import control
        from workbench import jobs, server as server_mod

        # 1. 310-digit JSON integer in cny/run_s does not raise OverflowError; sets state_unreadable=True.
        val_ovf, is_bad = jobs._safe_finite_float(10 ** 310)
        self.assertEqual(val_ovf, 0.0)
        self.assertTrue(is_bad)
        sum_ovf, sum_bad = jobs._finalize_finite_sum(float("inf"), 4)
        self.assertEqual(sum_ovf, 0.0)
        self.assertTrue(sum_bad)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                app = server_mod.create_app(root / ".wb", root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

            # 2. Windows mixed-slash UNC (\/host\share) rejected before exists().
            unc_rec = {
                "id": "unc-mix", "kind": "one", "demo": True, "output_dir": r"\/evil-host\share\dir",
                "created_at": "2026-11-26T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-unc",
            }
            runner.records["unc-mix"] = unc_rec
            with mock.patch.object(server_mod, "_is_windows", return_value=True), \
                 mock.patch.object(server_mod.sys, "platform", "win32"), \
                 mock.patch.object(Path, "exists", side_effect=AssertionError("must reject before exists()")):
                resp_unc = client.post("/api/jobs/unc-mix/open-folder", headers=headers)
            self.assertEqual(resp_unc.status_code, 400)
            self.assertEqual(resp_unc.get_json()["code"], "open_folder_unsafe_target")

            # 3. pause() degrades gracefully (include_logs=False) when <id>.log is unsafe instead of 400 after mutating state.
            out_p = root / "pause-sym"
            (out_p / "inputs").mkdir(parents=True)
            victim = root / "victim2.txt"
            victim.write_text("nope", encoding="utf-8")
            p_rec = {
                "id": "p-sym", "kind": "one", "demo": True, "output_dir": str(out_p),
                "created_at": "2026-11-26T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-ps",
            }
            runner.records["p-sym"] = p_rec
            runner.save(p_rec)
            (runner.storage / "jobs" / "p-sym.log").symlink_to(victim)
            paused_snap = runner.pause("p-sym", operation_id="op-ps")
            self.assertEqual(paused_snap["status"], "pausing")
            self.assertIsNone(paused_snap["logs"])

            # 4. retrieve_only drains inflight video segment even when an unrelated storyboard frame is missing.
            script = _sample_film(root, shots=2)
            out_m = root / "missing-frame-drain"
            (out_m / "inputs").mkdir(parents=True)
            (out_m / "frames").mkdir(parents=True)
            (out_m / "frames" / "s1-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            # Intentionally omit s1-2.png (unrelated missing frame with no error).
            film_path = out_m / "inputs" / "film.json"
            film_path.write_text(json.dumps(script), encoding="utf-8")
            job_obj = film.Job(out_m)
            job_obj.put("segs", "0", task="rh-paid-seg1", provider="runninghub")
            drained = []

            def _fake_stage_gen(job, film_d, segs, pics, mode, **kw):
                drained.append(kw.get("drain_only"))
                raise control.JobPaused()

            with mock.patch.object(film, "stage_generate", side_effect=_fake_stage_gen):
                with self.assertRaises(control.JobPaused):
                    film.run(out_m, film_path, "shot", drain_only=True)
            self.assertEqual(drained, [True])

            # 5. retrieve_only does NOT promote operation="segment" to pipeline if staged segment already has downloaded file/cny.
            script2 = _sample_film(root, shots=4)
            for idx, s in enumerate(script2["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            out_s = root / "seg-paid-unpub"
            (out_s / "inputs" / "segment-revpaid").mkdir(parents=True)
            (out_s / "frames").mkdir(parents=True)
            for s_obj in film.plan(script2["shots"]):
                for p_obj in film.refs(script2, s_obj, "shot"):
                    if p_obj["kind"] == "frame":
                        (out_s / "frames" / f"s{s_obj['idx'] + 1}-{p_obj['shot'] + 1}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out_s / "inputs" / "film.json").write_text(json.dumps(script2), encoding="utf-8")
            (out_s / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "output_dir": str(out_s), "lang": "en",
                "frames": "shot", "operation": "segment", "segment": 1, "segment_revision": "revpaid", "film": script2,
            }), encoding="utf-8")
            (out_s / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "revpaid", "version": None, "prompt": "p", "prompt_format": "source",
                "source_version": "sv", "reference_version": "rv", "previous": {}, "applied": False, "generated": False,
                "error": "publish failed",
            }), encoding="utf-8")
            (out_s / "inputs" / "segment-revpaid" / "state.json").write_text(json.dumps({
                "segs": {"0": {"file": str(out_s / "inputs" / "segment-revpaid" / "clips" / "seg1.mp4"), "cny": 1.5}},
            }), encoding="utf-8")
            (out_s / "state.json").write_text(json.dumps({
                "frames": {}, "segs": {"1": {"task": "rh-sib-2", "provider": "runninghub"}},
            }), encoding="utf-8")
            runner.records["p-sym"]["status"] = "paused"
            runner.records["seg-paid"] = {
                "id": "seg-paid", "kind": "film", "demo": False, "output_dir": str(out_s),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-sp",
            }
            runner.save(runner.records["seg-paid"])
            rev_ver = runner.snapshot("seg-paid")["review"]["version"]
            (out_s / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_ver, "dirty_segments": []}), encoding="utf-8"
            )
            runner.env_provider = None
            with mock.patch.object(runner, "launch"):
                runner.resume("seg-paid", {"RUNNINGHUB_API_KEY": "rh-key-12345678", "LLM_API_KEY": "llm-key-12345678"}, intent="retrieve_only", operation_id="op-sp")
            # Must stay operation="segment" and NOT erase segment-edit.json!
            self.assertEqual(json.loads((out_s / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "segment")
            self.assertTrue((out_s / "inputs" / "segment-edit.json").exists())

            # 6. Workbench resume(retrieve_only) keeps operation="pipeline" even if an unrelated frame is missing,
            #    and ignores broken COMFYUI_PRESET during drain_only preflight/stage_generate.
            runner.records["seg-paid"]["status"] = "paused"
            (out_m / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "output_dir": str(out_m), "lang": "en",
                "frames": "shot", "operation": "pipeline", "film": script,
            }), encoding="utf-8")
            runner.records["miss-pipe"] = {
                "id": "miss-pipe", "kind": "film", "demo": False, "output_dir": str(out_m),
                "created_at": "2026-11-26T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-mp",
            }
            runner.save(runner.records["miss-pipe"])
            with mock.patch.object(runner, "launch"):
                runner.resume(
                    "miss-pipe",
                    {"RUNNINGHUB_API_KEY": "rh-key-12345678", "COMFYUI_PRESET": "broken"},
                    intent="retrieve_only",
                    operation_id="op-mp",
                )
            self.assertEqual(json.loads((out_m / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "pipeline")


class ShipPass1ReviewRegressionsTest(unittest.TestCase):
    """Regressions for Step 9 Pass 1 specialist, red-team, and exploratory QA findings."""

    # Value: protects=drain_only invalid video_settings key_fp enforcement and non-500 preflight/probe handling across inputs.py, segments.py, and server.py; fails_when=invalid COMFYUI_URL bypasses expected_key_fp to leak rotated COMFYUI_API_KEY or invalid COMFYUI_PRESET/COMFYUI_RESOLUTION causes 400/500 on retrieve_only; why_new=existing tests injected no comfyui_key_fp and never tested mismatched key rejection or broken COMFYUI_PRESET under drain_only; seam=none; no_claim=live ComfyUI HTTPS handshake (mocked probe_comfyui; unit only)
    def test_drain_only_invalid_config_enforces_key_fp_and_never_500s(self):
        from h3ref import colab_runtime
        from workbench import inputs, segments
        from workbench.server import create_app

        saved_url = "https://old-node.trycloudflare.com"
        old_key = "oldkey"
        new_key = "newkey"
        old_fp = comfy.key_fingerprint(old_key)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text("", encoding="utf-8")
            app = create_app(root / ".workbench", env_file)
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            runner = app.extensions["jobs"]

            out = root / "one-comfy"
            (out / "inputs").mkdir(parents=True)
            req = {
                "kind": "one", "demo": False, "prompt": "walk", "output_dir": str(out),
                "seconds": 5, "aspect": "9:16", "operation": "pipeline",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "task": "comfy-task-1", "provider": "comfyui",
                "comfyui_url": saved_url, "comfyui_key_fp": old_fp,
            }), encoding="utf-8")
            rec = {
                "id": "kfp-1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-29T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-kfp-1",
            }
            runner.records["kfp-1"] = rec
            runner.save(rec)

            # 1. Rotated key + invalid global COMFYUI_URL must reject removed endpoint (no key leak).
            rotated_env = {"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": "not-a-valid-url", "COMFYUI_API_KEY": new_key}
            urls_bad, needs_pool_bad = inputs.resumable_comfyui_state({**req, "drain_only": True}, rotated_env)
            self.assertEqual(urls_bad, [])
            self.assertTrue(needs_pool_bad)

            # HTTP /resume with rotated key + invalid COMFYUI_URL returns 400 (never 500 and never probes saved_url).
            runner.env_provider = lambda: dict(rotated_env)
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(colab_runtime, "probe_comfyui", side_effect=AssertionError("must not probe leaked endpoint")):
                r_rot = client.post(
                    "/api/jobs/kfp-1/resume",
                    json={"intent": "retrieve_only", "operation_id": "op-kfp-1"},
                    headers={"X-Workbench": "1", "Accept-Language": "en"},
                )
            self.assertEqual(r_rot.status_code, 400, r_rot.get_json())

            # 2. Matching key_fp + broken COMFYUI_PRESET / COMFYUI_RESOLUTION succeeds in preflight & HTTP /resume.
            broken_preset_env = {
                "VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": "not-a-valid-url",
                "COMFYUI_PRESET": "broken", "COMFYUI_RESOLUTION": "bogus",
                "COMFYUI_API_KEY": old_key,
            }
            urls_ok, needs_pool_ok = inputs.resumable_comfyui_state({**req, "drain_only": True}, broken_preset_env)
            self.assertEqual(urls_ok, [saved_url])
            self.assertFalse(needs_pool_ok)
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"):
                inputs.preflight({**req, "drain_only": True}, broken_preset_env)

            runner.env_provider = lambda: dict(broken_preset_env)
            probed = []
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(colab_runtime, "probe_comfyui", side_effect=lambda e: (probed.append(dict(e)), {"online": True})[1]), \
                 mock.patch.object(runner, "launch") as m_launch:
                r_ok = client.post(
                    "/api/jobs/kfp-1/resume",
                    json={"intent": "retrieve_only", "operation_id": "op-kfp-1"},
                    headers={"X-Workbench": "1", "Accept-Language": "en"},
                )
            self.assertEqual(r_ok.status_code, 200, r_ok.get_json())
            m_launch.assert_called_once()
            self.assertEqual(probed[0]["COMFYUI_URL"], saved_url)
            self.assertEqual(probed[0]["COMFYUI_PRESET"], "")
            self.assertEqual(probed[0]["COMFYUI_RESOLUTION"], "")

            # 3. segments.preflight under drain_only tolerates invalid COMFYUI_PRESET for staged ComfyUI task.
            seg_out = root / "seg-comfy"
            (seg_out / "inputs" / "segment-rev1").mkdir(parents=True)
            script = _sample_film(root, shots=2)
            seg_req = {
                "kind": "film", "demo": False, "output_dir": str(seg_out), "lang": "en",
                "frames": "none", "operation": "segment", "segment": 1, "drain_only": True, "film": script,
            }
            (seg_out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "generated": False,
                "prompt": "p", "prompt_format": "source", "source_version": "sv", "reference_version": "rv", "previous": {},
            }), encoding="utf-8")
            (seg_out / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({
                "segs": {"0": {"task": "comfy-s1", "provider": "comfyui", "comfyui_url": saved_url, "comfyui_key_fp": old_fp}}
            }), encoding="utf-8")
            segments.preflight(seg_req, broken_preset_env)

    # Value: protects=end-to-end ComfyUI drain_only execution in film.stage_generate and h3ref.cmd_one when global video_settings are invalid; fails_when=worker crashes with ValueError on invalid COMFYUI_URL/COMFYUI_PRESET or skips key_fp verification during drain; why_new=prior tests mocked runner.launch and never executed real stage_generate or cmd_one drain under broken global video_settings; seam=none; no_claim=live ComfyUI HTTP calls (mocked comfy.poll/download and media.duration/last_frame; unit only)
    def test_drain_only_comfy_worker_survives_invalid_global_config_film_and_one(self):
        import importlib.util
        from h3ref import control

        saved_url = "https://worker-drain.trycloudflare.com"
        good_key = "goodkey"
        good_fp = comfy.key_fingerprint(good_key)
        bad_env = {
            "VIDEO_PROVIDER": "comfyui",
            "COMFYUI_URL": "not-a-valid-url",
            "COMFYUI_PRESET": "broken",
            "COMFYUI_API_KEY": good_key,
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            segs = film.plan(script["shots"])
            pics = {s["idx"]: film.refs(script, s, "none") for s in segs}
            out_film = root / "film-drain"
            job = film.Job(out_film)
            job.put("segs", "0", task="comfy-t1", provider="comfyui", comfyui_url=saved_url, comfyui_key_fp=good_fp, h3="h3")

            def fake_download(url, dest, **kw):
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"MP4DATA")

            with mock.patch.dict(os.environ, bad_env, clear=False), \
                 mock.patch.object(comfy, "poll", return_value={"state": "done", "url": "https://example.invalid/s1.mp4", "cny": 0.0, "run_seconds": 9}), \
                 mock.patch.object(comfy, "download", side_effect=fake_download), \
                 mock.patch.object(media, "duration", return_value=6.0), \
                 mock.patch.object(media, "last_frame"):
                with self.assertRaises(control.JobPaused):
                    film.stage_generate(job, script, segs, pics, "none", drain_only=True)
            self.assertTrue((out_film / "clips" / "seg1.mp4").is_file())
            self.assertEqual(job.state["segs"]["0"]["cny"], 0.0)

            # Mismatched key_fp must still fail in worker drain.
            out_mismatch = root / "film-mismatch"
            job_bad = film.Job(out_mismatch)
            job_bad.put("segs", "0", task="comfy-t2", provider="comfyui", comfyui_url=saved_url, comfyui_key_fp="wrong-fp", h3="h3")
            with mock.patch.dict(os.environ, bad_env, clear=False):
                with self.assertRaises(RuntimeError):
                    film.stage_generate(job_bad, script, segs, pics, "none", drain_only=True)

            # h3ref.cmd_one with H3_DRAIN_ONLY=1 survives invalid global video_settings.
            spec = importlib.util.spec_from_file_location("h3ref_cli_drain_mod", ROOT / "h3ref.py")
            cli_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli_mod)
            out_one = root / "one-drain"
            out_one.mkdir(parents=True)
            (out_one / "state.json").write_text(json.dumps({
                "task": "comfy-one-1", "provider": "comfyui",
                "comfyui_url": saved_url, "comfyui_key_fp": good_fp, "h3": "h3",
            }), encoding="utf-8")
            prompt_p = root / "p.txt"
            prompt_p.write_text("walk", encoding="utf-8")
            img_p = root / "hero.png"
            args = mock.Mock(out=str(out_one), prompt=str(prompt_p), image=[str(img_p)], seconds=5, aspect="9:16", seed=1, check=False)
            with mock.patch.dict(os.environ, {**bad_env, "H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(cli_mod.comfy, "poll", return_value={"state": "done", "url": "https://example.invalid/one.mp4", "cny": 0.0, "run_seconds": 7}), \
                 mock.patch.object(cli_mod.comfy, "download", side_effect=fake_download), \
                 mock.patch.object(cli_mod.media, "duration", return_value=5.0):
                cli_mod.cmd_one(args)
            self.assertTrue((out_one / "clip.mp4").is_file())

    # Value: protects=retrieve_only with unapplied redo never assembles stale film.mp4 or wipes review dirty_segments; fails_when=storyboard.run omits redo or film.run assembles stale seg1 and exits 0; why_new=no existing test ran storyboard.run with drain_only=True and unapplied redo while seg2 drained to completion; seam=none; no_claim=real ffmpeg join (media.join asserted uncalled; unit only)
    def test_retrieve_only_with_unapplied_redo_preserves_dirty_segments_and_skips_assembly(self):
        from h3ref import control
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            out = root / "redo-drain"
            (out / "inputs").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            for seg_obj in film.plan(script["shots"]):
                for pic_obj in film.refs(script, seg_obj, "shot"):
                    if pic_obj["kind"] == "frame":
                        (out / "frames" / f"s{seg_obj['idx'] + 1}-{pic_obj['shot'] + 1}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out / "clips" / "seg1.mp4").write_bytes(b"STALE_SEG1")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": "v1", "dirty_segments": [1]}), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "redo": [1], "reset_applied": False,
                "drain_only": True, "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            fjob = film.Job(out)
            fjob.put("segs", "0", file=str(out / "clips" / "seg1.mp4"), cny=0.2, h3="h3")
            fjob.put("segs", "1", task="rh-seg2", provider="runninghub", h3="h3")

            def fake_dl(url, dest, **kw):
                Path(dest).write_bytes(b"FRESH_SEG2")

            with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "https://example.invalid/s2.mp4", "cny": 0.12, "run_seconds": 10}), \
                 mock.patch.object(http, "download", side_effect=fake_dl), \
                 mock.patch.object(media, "duration", return_value=6.0), \
                 mock.patch.object(media, "last_frame"), \
                 mock.patch.object(media, "join", side_effect=AssertionError("must not assemble stale film")):
                with self.assertRaises(control.JobPaused):
                    storyboard.run(req)

            self.assertTrue((out / "clips" / "seg2.mp4").is_file())
            self.assertFalse((out / "film.mp4").exists())
            self.assertEqual(json.loads((out / "inputs" / "review.json").read_text(encoding="utf-8"))["dirty_segments"], [1])

    # Value: protects=resume(intent=retrieve_only) routes unsubmitted operation=frame or frames to pipeline drain when only video segments are in-flight; fails_when=resume stays on operation=frame/frames causing infinite exit-75 loop or requires APIMART_API_KEY; why_new=existing retrieve_only tests only covered segment/rewrite/assemble and frame-with-inflight-frame; seam=none; no_claim=live worker process spawn (mocked runner.launch; unit only)
    def test_retrieve_only_from_unsubmitted_frame_edit_and_frames_routes_to_pipeline_drain(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0

            for case_op in ("frame", "frames"):
                out = root / f"case-{case_op}"
                (out / "inputs").mkdir(parents=True)
                (out / "frames").mkdir(parents=True)
                (out / "clips").mkdir(parents=True)
                seg1_clip = out / "clips" / "seg1.mp4"
                seg1_clip.write_bytes(b"SEG1_DONE")
                frame_entries = {}
                for seg_obj in film.plan(script["shots"]):
                    for pic_obj in film.refs(script, seg_obj, "shot"):
                        if pic_obj["kind"] == "frame":
                            fkey = f"s{seg_obj['idx'] + 1}-{pic_obj['shot'] + 1}"
                            fpath = out / "frames" / f"{fkey}.png"
                            fpath.write_bytes(b"\x89PNG\r\n\x1a\n")
                            frame_entries[fkey] = {"file": str(fpath), "prompt": "ok"}
                (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
                (out / "inputs" / "request.json").write_text(json.dumps({
                    "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                    "frames": "shot", "operation": case_op, "film": script,
                }), encoding="utf-8")
                if case_op == "frame":
                    (out / "inputs" / "frame-edit.json").write_text(json.dumps({
                        "key": "s1-1", "prompt": "edited", "task": None, "applied": False, "downloaded": False,
                    }), encoding="utf-8")
                (out / "state.json").write_text(json.dumps({
                    "frames": frame_entries,
                    "segs": {
                        "0": {"file": str(seg1_clip), "cny": 0.2},
                        "1": {"task": "rh-seg2-inflight", "provider": "runninghub"},
                    },
                }), encoding="utf-8")
                jid = f"rt-{case_op}"
                runner.records[jid] = {
                    "id": jid, "kind": "film", "demo": False, "output_dir": str(out),
                    "created_at": "2026-11-29T00:00:00+0000", "status": "paused", "error": None,
                    "lang": "en", "operation": case_op, "operation_id": f"op-{case_op}",
                }
                runner.save(runner.records[jid])
                snap = runner.snapshot(jid, include_logs=False)
                self.assertEqual(snap["recovery_action"], "retrieve_only")
                # Notice: NO APIMART_API_KEY in env, and review is NOT confirmed!
                with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                     mock.patch.object(runner, "launch") as m_launch:
                    runner.resume(jid, {"RUNNINGHUB_API_KEY": "rh-val-123456"}, intent="retrieve_only", operation_id=f"op-{case_op}")
                m_launch.assert_called_once()
                saved_req = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
                self.assertEqual(saved_req["operation"], "pipeline")
                self.assertTrue(saved_req["drain_only"])
                self.assertTrue(saved_req["drain_no_assemble"])
                if case_op == "frame":
                    # Unsubmitted errorless frame-edit.json draft is preserved with _restore_operation='frame'.
                    self.assertTrue((out / "inputs" / "frame-edit.json").is_file())
                    self.assertEqual(saved_req.get("_restore_operation"), "frame")
                    runner.records[jid]["status"] = "paused"
                    snap_after = runner.snapshot(jid, include_logs=False)
                    self.assertTrue(snap_after["can_resume_video"])
                else:
                    runner.records[jid]["status"] = "paused"
                    self.assertTrue(runner.snapshot(jid, include_logs=False)["review"]["ready"])

    # Value: protects=Jobs.__init__ startup recovery preserves live worker PID on Windows and POSIX without worker.lock; fails_when=Windows startup clears live pid via worker_locked()==False and converts stopping to stopped; why_new=prior startup recovery test only exercised POSIX worker_locked and skipped os.name=='nt' with live process_alive; seam=none; no_claim=actual Win32 OpenProcess API (mocked os.name and process_alive; unit only)
    def test_startup_recovery_preserves_live_pid_on_windows_and_posix_without_lock(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)
            out = root / "win-live"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "winlive1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-29T00:00:00+0000", "status": "stopping", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-w1", "pid": 99999,
            }
            (storage / "jobs" / "winlive1.json").write_text(json.dumps(rec), encoding="utf-8")
            with mock.patch.object(jobs.os, "name", "nt"), \
                 mock.patch.object(jobs, "process_alive", return_value=True):
                runner = jobs.Jobs(root, storage)
                self.addCleanup(runner.close)
                loaded = runner.records["winlive1"]
                self.assertEqual(loaded["status"], "interrupted")
                self.assertEqual(loaded.get("pid"), 99999)
                with self.assertRaises(jobs.InputError) as avail_err:
                    runner.available()
                self.assertEqual(avail_err.exception.key, "alive")
                with self.assertRaises(jobs.JobControlStateError) as del_err:
                    runner.delete("winlive1")
                self.assertEqual(del_err.exception.key, "job_delete_active")

            # POSIX without worker.lock file still retains live orphaned process-group leader via _posix_group_alive,
            # while ignoring recycled os.getpid().
            storage2 = root / "storage-posix"
            (storage2 / "jobs").mkdir(parents=True)
            (storage2 / "jobs" / "poslive1.json").write_text(json.dumps({**rec, "id": "poslive1", "pid": 88888}), encoding="utf-8")
            with mock.patch.object(jobs.os, "name", "posix"), \
                 mock.patch.object(jobs, "worker_locked", return_value=False), \
                 mock.patch.object(jobs, "_posix_group_alive", return_value=True):
                runner2 = jobs.Jobs(root, storage2)
                self.addCleanup(runner2.close)
                self.assertEqual(runner2.records["poslive1"]["status"], "interrupted")
                self.assertEqual(runner2.records["poslive1"].get("pid"), 88888)

    # Value: protects=Jobs.stop() unsafe-log timeout status fidelity (202 stopping / 500 cleanup_failed), _bg_stop OSError resilience, and runtime cleanup_failed summary refresh; fails_when=stop timeout fabricates 200 stopped on symlinked log, _bg_stop stalls on save OSError, or cleanup_resolved leaves stale summary fields; why_new=prior stop tests used normal log files and never injected save OSError or checked post-resolution summary refresh; seam=none; no_claim=OS process group signaling (mocked stop_child; unit only)
    def test_stop_timeout_unsafe_log_and_bg_stop_save_error_and_cleanup_summary_refresh(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "stop-unsafe"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "stpun1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-29T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-su1",
            }
            runner.records["stpun1"] = rec
            runner.save(rec)
            # Symlink the log file so snapshot(include_logs=True) raises JobLogUnsafeError.
            target_outside = root / "outside.txt"
            target_outside.write_text("nope", encoding="utf-8")
            os.symlink(target_outside, runner.storage / "jobs" / "stpun1.log")

            release = threading.Event()
            rs = jobs.RunState("op-su1")
            runner._run_states["stpun1"] = rs
            runner.children["stpun1"] = mock.Mock(pid=12345)

            with mock.patch.object(jobs, "stop_child", side_effect=lambda c: release.wait(timeout=2.0)):
                code, body = runner.stop("stpun1", operation_id="op-su1", wait_seconds=0.05)
            release.set()
            self.assertEqual(code, 202)
            self.assertEqual(body["status"], "stopping")
            self.assertEqual(body["poll_url"], "/api/jobs/stpun1")

            # Also verify fallback when snapshot raises OSError even with include_logs=False.
            with mock.patch.object(runner, "snapshot", side_effect=OSError("disk glitch")):
                code_err, body_err = runner.stop("stpun1", operation_id="op-su1", wait_seconds=0.01)
            self.assertEqual(code_err, 202)
            self.assertEqual(body_err["status"], "stopping")
            self.assertEqual(body_err["poll_url"], "/api/jobs/stpun1")

            # Idempotent stopped replay tolerates symlinked log via include_logs=False.
            rec["status"] = "stopped"
            code_idem, body_idem = runner.stop("stpun1", operation_id="op-su1")
            self.assertEqual(code_idem, 200)
            self.assertEqual(body_idem["status"], "stopped")
            self.assertIsNone(body_idem["logs"])

            # _bg_stop signals run_state.event even when self.save raises OSError.
            rec2 = {
                "id": "stpun2", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-29T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-su2",
            }
            runner.records["stpun2"] = rec2
            rs2 = jobs.RunState("op-su2")
            runner._run_states["stpun2"] = rs2
            runner.children["stpun2"] = mock.Mock(pid=23456)
            save_calls = {"n": 0}
            orig_save = runner.save

            def flaky_save(r):
                save_calls["n"] += 1
                if save_calls["n"] >= 2:
                    raise OSError("disk full")
                return orig_save(r)

            with mock.patch.object(runner, "save", side_effect=flaky_save), \
                 mock.patch.object(jobs, "stop_child", side_effect=TimeoutError("stuck")):
                code2, body2 = runner.stop("stpun2", operation_id="op-su2", wait_seconds=1.0)
            self.assertEqual(code2, 500)
            self.assertTrue(rs2.event.is_set())
            self.assertTrue(body2["cleanup_failed"])

            # Runtime cleanup_failed resolution refreshes persisted summary fields.
            runner.children.pop("stpun2", None)
            (out / "state.json").write_text(json.dumps({"task": "live-task-after", "cny": 0.42}), encoding="utf-8")
            rec2["progress_summary"] = "stale-summary"
            rec2["has_unsettled_tasks"] = False
            rec2["cost_cny"] = 0.0
            with mock.patch.object(jobs, "worker_locked", return_value=False), \
                 mock.patch.object(jobs, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs, "process_alive", return_value=False):
                alive, _ = runner._record_owns_live_process(rec2, mutate_stale=True)
            self.assertFalse(alive)
            self.assertFalse(rec2["cleanup_failed"])
            self.assertTrue(rec2["cleanup_resolved"])
            self.assertTrue(rec2["has_unsettled_tasks"])
            self.assertAlmostEqual(rec2["cost_cny"], 0.42, places=3)

    # Value: protects=film.run drains pre-existing in-flight video segments when graceful pause triggers during stage_prompts or stage_frames; fails_when=stage_prompts or stage_frames JobPaused exits 75 immediately without polling/downloading accepted seg1 task; why_new=prior film.run pause tests paused inside stage_generate or drain_only, not live pause during stage_prompts/stage_frames with a pre-existing in-flight segment; seam=none; no_claim=live LLM or RunningHub network calls (mocked rewrite.rewrite and rh.poll; unit only)
    def test_pause_during_stage_prompts_and_stage_frames_drains_inflight_video_segments(self):
        from h3ref import control
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0

            # Case 1: Live pause during stage_prompts drains pre-existing in-flight seg 1.
            out1 = root / "pause-prompts"
            (out1 / "inputs").mkdir(parents=True)
            film_path1 = out1 / "inputs" / "film.json"
            film_path1.write_text(json.dumps(script), encoding="utf-8")
            job1 = film.Job(out1)
            job1.put("segs", "0", task="rh-inflight-1", provider="runninghub", h3="existing-h3")
            paused_flag = {"on": False}

            def fake_rewrite(*a, **kw):
                paused_flag["on"] = True
                raise control.JobPaused()

            def fake_dl(url, dest, **kw):
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"SEG1_DRAINED")

            with mock.patch.object(rewrite, "rewrite", side_effect=fake_rewrite), \
                 mock.patch.object(rh, "poll", return_value={"state": "done", "url": "https://example.invalid/s1.mp4", "cny": 0.11, "run_seconds": 8}), \
                 mock.patch.object(http, "download", side_effect=fake_dl), \
                 mock.patch.object(media, "duration", return_value=6.0), \
                 mock.patch.object(media, "last_frame"):
                with self.assertRaises(control.JobPaused):
                    film.run(out1, film_path1, mode="none", should_pause=lambda: paused_flag["on"])
            self.assertTrue((out1 / "clips" / "seg1.mp4").is_file())

            # Case 2: Live pause during stage_frames drains pre-existing in-flight seg 1.
            out2 = root / "pause-frames"
            (out2 / "inputs").mkdir(parents=True)
            film_path2 = out2 / "inputs" / "film.json"
            film_path2.write_text(json.dumps(script), encoding="utf-8")
            job2 = film.Job(out2)
            job2.put("segs", "0", task="rh-inflight-2", provider="runninghub", h3="existing-h3")
            with mock.patch.object(film, "stage_frames", side_effect=control.JobPaused()), \
                 mock.patch.object(rh, "poll", return_value={"state": "done", "url": "https://example.invalid/s1.mp4", "cny": 0.11, "run_seconds": 8}), \
                 mock.patch.object(http, "download", side_effect=fake_dl), \
                 mock.patch.object(media, "duration", return_value=6.0), \
                 mock.patch.object(media, "last_frame"):
                with self.assertRaises(control.JobPaused):
                    film.run(out2, film_path2, mode="shot", should_pause=lambda: True)
            self.assertTrue((out2 / "clips" / "seg1.mp4").is_file())

    # Value: protects=Jobs.restart() handles legacy inputs/request.json without explicit operation key; fails_when=restart indexes request['operation'] directly causing KeyError HTTP 500 on resume; why_new=all prior tests wrote explicit operation='pipeline' into request.json; seam=none; no_claim=live worker spawn (mocked runner.launch; unit only)
    def test_restart_defaults_missing_operation_on_legacy_request_json(self):
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text("RUNNINGHUB_API_KEY=rh-val-123456\n", encoding="utf-8")
            app = create_app(root / ".workbench", env_file)
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            runner = app.extensions["jobs"]
            out = root / "legacy-one"
            (out / "inputs").mkdir(parents=True)
            # Legacy request.json deliberately omits "operation".
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "prompt": "walk", "output_dir": str(out), "seconds": 5, "aspect": "9:16",
            }), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"task": "rh-leg-1", "provider": "runninghub"}), encoding="utf-8")
            rec = {
                "id": "legop1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-29T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-leg-1",
            }
            runner.records["legop1"] = rec
            runner.save(rec)
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(runner, "launch") as m_launch:
                resp = client.post(
                    "/api/jobs/legop1/resume",
                    json={"intent": "retrieve_only", "operation_id": "op-leg-1"},
                    headers={"X-Workbench": "1", "Accept-Language": "en"},
                )
            self.assertEqual(resp.status_code, 200, resp.get_json())
            m_launch.assert_called_once()
            self.assertEqual(json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "pipeline")

    # Value: protects=h3ref/comfy.py assert_resume_endpoint_key_allowed env fallback has os imported and enforces key_fp without NameError; fails_when=os is unimported and raises NameError on invalid video config; why_new=prior tests passed allow_invalid_config=True and never hit the os.environ.get('H3_DRAIN_ONLY') branch; seam=none; no_claim=live ComfyUI HTTP calls (pure unit check)
    def test_assert_resume_endpoint_key_allowed_env_drain_and_normal_no_name_error(self):
        from h3ref import comfy

        key = "goodkey"
        fp = comfy.key_fingerprint(key)
        with mock.patch.dict(os.environ, {"COMFYUI_PRESET": "broken", "COMFYUI_API_KEY": key, "H3_DRAIN_ONLY": "1"}, clear=False):
            comfy.assert_resume_endpoint_key_allowed("https://old.example.com", expected_key_fp=fp)
            with self.assertRaises(RuntimeError):
                comfy.assert_resume_endpoint_key_allowed("https://old.example.com", expected_key_fp="deadbeef00000000")
        with mock.patch.dict(os.environ, {"COMFYUI_PRESET": "broken", "COMFYUI_API_KEY": key, "H3_DRAIN_ONLY": ""}, clear=False):
            with self.assertRaises(ValueError):
                comfy.assert_resume_endpoint_key_allowed("https://old.example.com", expected_key_fp=fp)

    # Value: protects=film._comfy_endpoint_kwargs passes explicit base_url under drain_only when COMFYUI_URL matches saved URL while COMFYUI_PRESET is invalid so real comfy.poll succeeds; fails_when=_comfy_endpoint_kwargs returns {} and comfy.poll crashes via config.video_settings(); why_new=prior drain test broke COMFYUI_URL instead of COMFYUI_PRESET and mocked comfy.poll; seam=none; no_claim=live ComfyUI network (mocked http.request only)
    def test_drain_only_valid_comfy_url_invalid_preset_passes_base_url_to_real_poll(self):
        from h3ref import comfy

        env = {
            "VIDEO_PROVIDER": "comfyui",
            "COMFYUI_URL": "https://node.trycloudflare.com",
            "COMFYUI_PRESET": "broken",
            "COMFYUI_API_KEY": "goodkey",
        }
        payload = {"t1": {"status": {"status_str": "success"}, "outputs": {"1": {"videos": [{"filename": "out.mp4", "type": "output"}]}}}}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(http, "request", return_value=payload) as m_req:
            ep_kw = film._comfy_endpoint_kwargs("https://node.trycloudflare.com", drain_only=True)
            self.assertEqual(ep_kw, {"base_url": "https://node.trycloudflare.com"})
            res = comfy.poll("t1", **ep_kw)
            self.assertEqual(res["state"], "done")
            m_req.assert_called()

    # Value: protects=mixed multi-segment ComfyUI preflight and offline ensure_video_runtime under drain_only with invalid video config return HTTP 400 instead of HTTP 500; fails_when=inputs.preflight raises uncaught ValueError or server.py ensure_video_runtime raises KeyError on comfyui_api_key; why_new=prior drain tests used single-segment kind='one' or mocked probe_comfyui online=True; seam=none; no_claim=live Colab tunnel (mocked probe_comfyui only)
    def test_drain_only_mixed_comfy_preflight_and_offline_server_return_400_not_500(self):
        from h3ref import colab_runtime, comfy
        from workbench import inputs
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            out = root / "mixed-comfy"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            old_fp = comfy.key_fingerprint("oldkey")
            new_fp = comfy.key_fingerprint("newkey")
            (out / "state.json").write_text(json.dumps({
                "segs": {
                    "0": {"task": "c-0", "provider": "comfyui", "comfyui_url": "https://a.trycloudflare.com", "comfyui_key_fp": new_fp},
                    "1": {"task": "c-1", "provider": "comfyui", "comfyui_url": "https://b.trycloudflare.com", "comfyui_key_fp": old_fp},
                }
            }), encoding="utf-8")
            film_req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "none",
                "output_dir": str(out), "film": script, "drain_only": True, "lang": "en",
            }
            with self.assertRaises(inputs.InputError):
                inputs.preflight(film_req, {"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": "not-a-valid-url", "COMFYUI_API_KEY": "newkey"})

            # Offline ComfyUI drain_only with invalid COMFYUI_PRESET + valid trycloudflare relocation URL returns HTTP 400 comfy_offline (not 500 KeyError).
            out2 = root / "offline-comfy"
            (out2 / "inputs").mkdir(parents=True)
            (out2 / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "operation": "pipeline", "prompt": "walk",
                "output_dir": str(out2), "seconds": 5, "aspect": "9:16",
            }), encoding="utf-8")
            (out2 / "state.json").write_text(json.dumps({
                "task": "c-one", "provider": "comfyui",
                "comfyui_url": "https://saved.trycloudflare.com", "comfyui_key_fp": new_fp,
            }), encoding="utf-8")
            env_file = root / ".env"
            env_file.write_text(
                "VIDEO_PROVIDER=comfyui\nCOMFYUI_URL=https://reloc.trycloudflare.com\nCOMFYUI_PRESET=broken\nCOMFYUI_API_KEY=newkey\n",
                encoding="utf-8",
            )
            app = create_app(root / ".workbench", env_file)
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            runner = app.extensions["jobs"]
            rec = {
                "id": "offc1", "kind": "one", "demo": False, "output_dir": str(out2),
                "created_at": "2026-11-29T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-offc-1",
            }
            runner.records["offc1"] = rec
            runner.save(rec)
            seen_probe_envs = []

            def fake_probe(probe_env):
                seen_probe_envs.append(dict(probe_env))
                return {"online": False, "configured": True, "devices": [], "nodes": [], "online_count": 0, "total_count": 2}

            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(colab_runtime, "probe_comfyui", side_effect=fake_probe):
                resp = client.post(
                    "/api/jobs/offc1/resume",
                    json={"intent": "retrieve_only", "operation_id": "op-offc-1"},
                    headers={"X-Workbench": "1", "Accept-Language": "en"},
                )
            self.assertEqual(resp.status_code, 400, resp.get_json())
            self.assertEqual(resp.get_json()["code"], "comfy_offline")
            self.assertEqual(len(seen_probe_envs), 1)
            self.assertIn("https://saved.trycloudflare.com", seen_probe_envs[0]["COMFYUI_URL"])
            self.assertIn("https://reloc.trycloudflare.com", seen_probe_envs[0]["COMFYUI_URL"])

    # Value: protects=POSIX startup-recovered group leader blocks available()/delete()/has_active_work() and all Windows/POSIX PID probes ignore recycled os.getpid(); fails_when=_record_owns_live_process drops POSIX interrupted pid or recycled self-PID deadlocks server; why_new=prior startup test skipped POSIX available()/delete() and never passed pid=os.getpid() to Windows or cleanup_failed paths; seam=none; no_claim=OS process signaling (mocked os.name, worker_locked, _posix_group_alive, process_alive)
    def test_posix_interrupted_group_alive_blocks_and_recycled_self_pid_never_deadlocks(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "pid-case"
            (out / "inputs").mkdir(parents=True)
            base_rec = {
                "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-29T00:00:00+0000", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-pid-1",
            }

            # 1. POSIX startup-recovered interrupted group leader blocks available(), delete(), has_active_work(), then clears once group exits.
            st1 = root / "st-posix-live"
            (st1 / "jobs").mkdir(parents=True)
            (st1 / "jobs" / "poslive1.json").write_text(json.dumps({**base_rec, "id": "poslive1", "status": "stopping", "pid": 88888}), encoding="utf-8")
            group_alive = {"v": True}
            with mock.patch.object(jobs.os, "name", "posix"), \
                 mock.patch.object(jobs, "worker_locked", return_value=False), \
                 mock.patch.object(jobs, "_posix_group_alive", side_effect=lambda p: group_alive["v"]):
                r1 = jobs.Jobs(root, st1)
                self.addCleanup(r1.close)
                self.assertEqual(r1.records["poslive1"]["status"], "interrupted")
                self.assertTrue(r1.has_active_work())
                with self.assertRaises(jobs.InputError) as e_avail:
                    r1.available()
                self.assertEqual(e_avail.exception.key, "alive")
                with self.assertRaises(jobs.JobControlStateError) as e_del:
                    r1.delete("poslive1")
                self.assertEqual(e_del.exception.key, "job_delete_active")
                self.assertEqual(r1.records["poslive1"].get("pid"), 88888)
                group_alive["v"] = False
                self.assertFalse(r1.has_active_work())
                r1.available()
                self.assertNotIn("pid", r1.records["poslive1"])

            # 2. Windows: stopping, interrupted (2nd restart), and cleanup_failed records with pid=os.getpid() never deadlock.
            st2 = root / "st-win-self"
            (st2 / "jobs").mkdir(parents=True)
            (st2 / "jobs" / "winself1.json").write_text(json.dumps({**base_rec, "id": "winself1", "status": "stopping", "pid": os.getpid()}), encoding="utf-8")
            (st2 / "jobs" / "winself2.json").write_text(json.dumps({**base_rec, "id": "winself2", "status": "interrupted", "pid": os.getpid()}), encoding="utf-8")
            (st2 / "jobs" / "winself3.json").write_text(json.dumps({**base_rec, "id": "winself3", "status": "stopped", "cleanup_failed": True, "pid": os.getpid()}), encoding="utf-8")
            with mock.patch.object(jobs.os, "name", "nt"), \
                 mock.patch.object(jobs, "process_alive", return_value=True):
                r2 = jobs.Jobs(root, st2)
                self.addCleanup(r2.close)
                self.assertEqual(r2.records["winself1"]["status"], "stopped")
                self.assertNotIn("pid", r2.records["winself1"])
                self.assertFalse(r2.records["winself3"]["cleanup_failed"])
                self.assertTrue(r2.records["winself3"]["cleanup_resolved"])
                self.assertNotIn("pid", r2.records["winself3"])
                self.assertFalse(r2.has_active_work())
                r2.available()
                self.assertNotIn("pid", r2.records["winself2"])

            # 3. POSIX lockless stopping and cleanup_failed records with pid=os.getpid() settle and never deadlock.
            st3 = root / "st-posix-self"
            (st3 / "jobs").mkdir(parents=True)
            (st3 / "jobs" / "posself1.json").write_text(json.dumps({**base_rec, "id": "posself1", "status": "stopping", "pid": os.getpid()}), encoding="utf-8")
            (st3 / "jobs" / "posself2.json").write_text(json.dumps({**base_rec, "id": "posself2", "status": "stopped", "cleanup_failed": True, "pid": os.getpid()}), encoding="utf-8")
            with mock.patch.object(jobs.os, "name", "posix"), \
                 mock.patch.object(jobs, "worker_locked", return_value=False), \
                 mock.patch.object(jobs, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs, "process_alive", return_value=True):
                r3 = jobs.Jobs(root, st3)
                self.addCleanup(r3.close)
                self.assertEqual(r3.records["posself1"]["status"], "stopped")
                self.assertNotIn("pid", r3.records["posself1"])
                self.assertFalse(r3.records["posself2"]["cleanup_failed"])
                self.assertTrue(r3.records["posself2"]["cleanup_resolved"])
                self.assertNotIn("pid", r3.records["posself2"])
                self.assertFalse(r3.has_active_work())
                r3.available()

    # Value: protects=retrieve_only routing from operation='frame' handles failed/unsubmitted frame-edit.json, simultaneous pending frame+video tasks, frame-edit.json cleanup, and storyboard drain_only resume_frame_tasks=True; fails_when=failed frame edit traps video drain, concurrent frame+video leaves operation='frame' without frame-edit.json, or orphaned frame-edit.json wedges review_status; why_new=prior retrieve_only frame routing test only tested task=None with no pending frames and never checked unlinking or storyboard resume_frame_tasks; seam=none; no_claim=live APIMart/RunningHub calls (mocked launch and film.run; unit only)
    def test_retrieve_only_frame_routing_failed_unsubmitted_and_concurrent_frame_video(self):
        from workbench import jobs, storyboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0

            def _setup_case(name, frame_edit_doc, frames_state):
                runner = jobs.Jobs(root, root / f"st-{name}")
                self.addCleanup(runner.close)
                out = root / name
                (out / "inputs").mkdir(parents=True)
                (out / "frames").mkdir(parents=True)
                for fkey in ("s1-1", "s1-2", "s2-1", "s2-2"):
                    (out / "frames" / f"{fkey}.png").write_bytes(b"PNG")
                (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
                (out / "inputs" / "request.json").write_text(json.dumps({
                    "kind": "film", "demo": False, "operation": "frame", "frames": "shot",
                    "output_dir": str(out), "film": script, "lang": "en",
                }), encoding="utf-8")
                (out / "inputs" / "frame-edit.json").write_text(json.dumps(frame_edit_doc), encoding="utf-8")
                (out / "state.json").write_text(json.dumps({
                    "frames": frames_state,
                    "segs": {"1": {"task": "rh-live-2", "provider": "runninghub", "h3": "prompt-2"}},
                }), encoding="utf-8")
                rec = {
                    "id": f"j{name}", "kind": "film", "demo": False, "output_dir": str(out),
                    "created_at": "2026-11-29T00:00:00+0000", "status": "paused", "error": None,
                    "lang": "en", "operation": "frame", "operation_id": f"op-{name}",
                }
                runner.records[rec["id"]] = rec
                runner.save(rec)
                return runner, out, rec["id"]

            # Case A: Terminally failed frame-edit.json routes to pipeline without requiring APIMART_API_KEY and unlinks frame-edit.json.
            r_a, out_a, jid_a = _setup_case(
                "failfe",
                {"key": "s1-1", "prompt": "p", "task": "ap-dead", "task_failed": True, "applied": False, "downloaded": False},
                {"s1-1": {"prompt": "p"}},
            )
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(r_a, "launch") as m_la:
                r_a.resume(jid_a, {"RUNNINGHUB_API_KEY": "rhkey"}, intent="retrieve_only", operation_id="op-failfe")
            m_la.assert_called_once()
            saved_a = json.loads((out_a / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_a["operation"], "pipeline")
            self.assertTrue(saved_a["drain_only"])
            self.assertFalse((out_a / "inputs" / "frame-edit.json").exists())
            st_a = json.loads((out_a / "state.json").read_text(encoding="utf-8"))
            self.assertTrue(st_a["frames"]["s1-1"]["task_failed"])

            # Case B: Applied frame-edit.json + pending frame s1-2 (with transient error) + pending seg 2 -> pipeline drain + resume_frame_tasks=True.
            r_b, out_b, jid_b = _setup_case(
                "bothfv",
                {"key": "s1-1", "prompt": "p", "task": "ap-done", "applied": True},
                {"s1-2": {"prompt": "p2", "task": "ap-live-2", "error": "transient"}},
            )
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(r_b, "launch") as m_lb:
                r_b.resume(jid_b, {"RUNNINGHUB_API_KEY": "rhkey", "APIMART_API_KEY": "apkey"}, intent="retrieve_only", operation_id="op-bothfv")
            m_lb.assert_called_once()
            saved_b = json.loads((out_b / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_b["operation"], "pipeline")
            self.assertTrue(saved_b["drain_only"])
            self.assertFalse((out_b / "inputs" / "frame-edit.json").exists())
            with mock.patch.object(film, "run") as m_film_run:
                storyboard.run(saved_b)
            m_film_run.assert_called_once()
            self.assertTrue(m_film_run.call_args.kwargs.get("drain_only"))
            self.assertTrue(m_film_run.call_args.kwargs.get("resume_frame_tasks"))

            # Case C: Unsubmitted errorless frame-edit.json draft is preserved during retrieve_only,
            #         records _restore_operation='frame', and restores operation='frame' upon settlement so the draft is never lost and never wedges.
            r_c, out_c, jid_c = _setup_case(
                "unsubfe",
                {"key": "s1-1", "prompt": "custom draft prompt", "character_reference_paths": ["/tmp/ref1.png"], "revision": "rev1", "previous": {}, "task": None, "applied": False},
                {"s1-1": {"prompt": "old"}},
            )
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(r_c, "launch") as m_lc:
                r_c.resume(jid_c, {"RUNNINGHUB_API_KEY": "rhkey"}, intent="retrieve_only", operation_id="op-unsubfe")
            m_lc.assert_called_once()
            self.assertTrue((out_c / "inputs" / "frame-edit.json").is_file())
            draft_kept = json.loads((out_c / "inputs" / "frame-edit.json").read_text(encoding="utf-8"))
            self.assertEqual(draft_kept["prompt"], "custom draft prompt")
            self.assertEqual(draft_kept["character_reference_paths"], ["/tmp/ref1.png"])
            req_c = json.loads((out_c / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_c["operation"], "pipeline")
            self.assertEqual(req_c.get("_restore_operation"), "frame")
            # Simulate drain worker settling (restores operation='frame' while keeping draft).
            jobs.Jobs._restore_drain_operation_if_needed(out_c, r_c.records[jid_c], req_c)
            self.assertEqual(r_c.records[jid_c]["operation"], "frame")
            self.assertEqual(json.loads((out_c / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "frame")
            r_c.records[jid_c]["status"] = "paused"
            snap_c = r_c.snapshot(jid_c, include_logs=False)
            self.assertTrue(snap_c["can_resume_video"])
            self.assertEqual(snap_c["recovery_action"], "resume_frames")


class ShipPass3AndStep11RegressionsTest(unittest.TestCase):
    """Regressions for all Pass 3 READ_ONLY + Step 11 (native, targeted, Codex) findings."""

    # Value: protects=Jobs.run() pre-spawn pause/stop settles atomically under self.lock and guards operation_id so a concurrent /resume is never overwritten to failed; fails_when=old run releases lock before finally and overwrites new run B; why_new=prior stop-A/resume-B test only mocked stop_child on a spawned child, never pre-spawn stop; seam=none; no_claim=OS thread scheduling (deterministic lock interleaving hook)
    def test_pre_spawn_stop_race_does_not_overwrite_subsequent_resume(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "pre-spawn-race"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "psr1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopping", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-A",
            }
            runner.records["psr1"] = rec
            rs_a = jobs.RunState("op-A")
            runner._run_states["psr1"] = rs_a
            req = {"kind": "one", "demo": True, "output_dir": str(out), "operation": "pipeline"}

            # Simulate a subsequent /resume launching op-B right as op-A finishes settling.
            # Because op-A settles atomically under self.lock, op-A must NOT re-enter finally and clobber op-B.
            resumed = {"done": False}
            orig_save = runner.save

            def save_with_interleave(r):
                orig_save(r)
                if not resumed["done"] and r.get("status") == "stopped":
                    resumed["done"] = True
                    # Pretend op-B takes over immediately once lock releases.
                    threading.Thread(
                        target=lambda: (
                            runner.lock.acquire(),
                            r.update(status="queued", operation_id="op-B", pid=55555, error=None),
                            runner.lock.release(),
                        ),
                        daemon=True,
                    ).start()

            with mock.patch.object(runner, "save", side_effect=save_with_interleave):
                runner.run(rec, req, {}, rs_a)
            # Wait briefly for the spawned op-B update thread to acquire the released lock.
            deadline = time.monotonic() + 2.0
            while rec.get("operation_id") != "op-B" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(rs_a.outcome.status, "stopped")
            self.assertEqual(rs_a.outcome.operation_id, "op-A")
            self.assertEqual(rec["status"], "queued")
            self.assertEqual(rec["operation_id"], "op-B")
            self.assertEqual(rec["pid"], 55555)

            # Also verify post-spawn finally skips record mutation when operation_id moved on.
            rec2 = {
                "id": "psr2", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-NEW", "pid": 77777,
            }
            runner.records["psr2"] = rec2
            rs_stale = jobs.RunState("op-OLD")
            runner._run_states["psr2"] = rs_stale
            runner.run(rec2, req, {}, rs_stale)
            self.assertEqual(rec2["status"], "queued")
            self.assertEqual(rec2["operation_id"], "op-NEW")
            self.assertEqual(rec2["pid"], 77777)
            self.assertTrue(rs_stale.event.is_set())

    # Value: protects=control.write_control_file rejects symlinks and never truncates/overwrites files outside output_dir via control.tmp or control.json symlinks; fails_when=write_json opens fixed inputs/control.tmp and follows symlinks outside output_dir; why_new=prior control tests never placed symlinks at control.tmp, control.json, or inputs/; seam=none; no_claim=NTFS junction edge cases (POSIX symlink unit test)
    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_control_write_rejects_symlinks_and_never_overwrites_outside_target(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "victim.txt"
            outside.write_text("KEEP-ME", encoding="utf-8")
            out = root / "job-sym"
            (out / "inputs").mkdir(parents=True)
            # 1. Pre-planted symlink at fixed inputs/control.tmp must be ignored (randomized O_EXCL temp used).
            os.symlink(outside, out / "inputs" / "control.tmp")
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            rec = {
                "id": "csym1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-cs1",
            }
            runner.records["csym1"] = rec
            runner.save(rec)
            runner.pause("csym1", operation_id="op-cs1")
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP-ME")
            self.assertTrue((out / "inputs" / "control.json").is_file())

            # 2. Symlink at inputs/control.json is refused and leaves outside untouched.
            (out / "inputs" / "control.json").unlink()
            os.symlink(outside, out / "inputs" / "control.json")
            rec["status"] = "running"
            with self.assertRaises(jobs.ControlWriteError):
                runner.pause("csym1", operation_id="op-cs1")
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP-ME")
            self.assertEqual(rec["status"], "running")

            # 3. Symlinked inputs/ directory is refused on write and untouched on unlink_control_file.
            out2 = root / "job-sym-dir"
            out2.mkdir()
            outside_dir = root / "outside-dir"
            outside_dir.mkdir()
            (outside_dir / "control.json").write_text("OUTSIDE-CTRL", encoding="utf-8")
            os.symlink(outside_dir, out2 / "inputs")
            rec2 = {**rec, "id": "csym2", "output_dir": str(out2), "status": "running", "operation_id": "op-cs2"}
            runner.records["csym2"] = rec2
            runner.save(rec2)
            with self.assertRaises(jobs.ControlWriteError):
                runner.pause("csym2", operation_id="op-cs2")
            from h3ref import control as h3_control
            h3_control.unlink_control_file(out2)
            self.assertEqual((outside_dir / "control.json").read_text(encoding="utf-8"), "OUTSIDE-CTRL")

    # Value: protects=Jobs.delete() blocks deleting offline legacy records lacking has_unsettled_tasks/state_unreadable unless force=True and acknowledge_unsettled=True; fails_when=delete treats missing keys as False and removes history for unmounted disks; why_new=prior delete tests only checked PR-1 records carrying explicit has_unsettled_tasks; seam=none; no_claim=OS mount table (missing directory simulates unmounted volume)
    def test_delete_offline_legacy_record_without_unsettled_fields_blocks_without_force(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            legacy_rec = {
                "id": "legdel1", "kind": "film", "demo": False,
                "output_dir": str(root / "unmounted-drive" / "job1"),
                "created_at": "2026-10-01T00:00:00+0000", "status": "interrupted", "error": "interrupted",
                "lang": "en", "operation": "pipeline", "operation_id": "op-legdel",
                # Deliberately omits has_unsettled_tasks and state_unreadable (legacy main schema).
            }
            runner.records["legdel1"] = legacy_rec
            runner.save(legacy_rec)
            with self.assertRaises(jobs.DeleteBlockedError) as ctx:
                runner.delete("legdel1")
            self.assertTrue(ctx.exception.state_unreadable)
            self.assertTrue(any(b.get("state") == "output_dir_missing" for b in ctx.exception.blocking_items))
            res = runner.delete("legdel1", force=True, acknowledge_unsettled=True)
            self.assertTrue(res["deleted"])

    # Value: protects=drain_only skips missing source reference image checks in inputs.validate, storyboard.run, and film.run so already-paid remote tasks can be retrieved after reference files move; fails_when=film.load(check_images=True) or inputs.image_path rejects missing cast/board PNGs before polling; why_new=all prior drain_only tests kept reference PNGs present on disk; seam=none; no_claim=live RunningHub/APIMart HTTP (mocked rh.poll and http.download)
    def test_drain_only_retrieves_paid_film_and_one_when_reference_images_deleted(self):
        from h3ref import control as h3_control
        from workbench import inputs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=2)
            # Delete all source character reference images after submission!
            for cast_item in script.get("cast") or []:
                Path(cast_item["picture"]).unlink(missing_ok=True)
            out = root / "missing-refs-film"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "none",
                "output_dir": str(out), "film": script, "drain_only": True, "lang": "en",
            }
            # 1. inputs.validate accepts missing images when drain_only=True.
            validated = inputs.validate(req, root, normalized_times=True)
            self.assertEqual(validated["kind"], "film")

            # 2. inputs.validate for kind='one' also accepts missing image when drain_only=True.
            one_req = {
                "kind": "one", "demo": False, "operation": "pipeline", "prompt": "walk",
                "seconds": 5, "aspect": "9:16", "images": [str(root / "gone.png")],
                "output_dir": str(root / "one-gone"), "drain_only": True,
            }
            self.assertEqual(inputs.validate(one_req, root)["kind"], "one")

            # 3. film.run(drain_only=True) loads film.json without check_images and polls/downloads paid seg 1.
            job = film.Job(out)
            job.put("segs", "0", task="rh-paid-missing-ref", provider="runninghub", h3="saved-h3")

            def fake_dl(url, dest, **kw):
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"RETRIEVED-SEG1")

            with mock.patch.object(rh, "poll", return_value={"state": "done", "url": "https://example.invalid/s1.mp4", "cny": 0.15, "run_seconds": 10}), \
                 mock.patch.object(http, "download", side_effect=fake_dl), \
                 mock.patch.object(media, "duration", return_value=6.0), \
                 mock.patch.object(media, "last_frame"), \
                 mock.patch.object(media, "join"):
                with self.assertRaises(h3_control.JobPaused):
                    film.run(out, out / "inputs" / "film.json", mode="none", drain_only=True, no_assemble=True)
            self.assertTrue((out / "clips" / "seg1.mp4").is_file())

    # Value: protects=read_log_chunk returns truncated=False when an active job log ends with an unterminated trailing line (no pagination infinite loop); fails_when=read_log_chunk returns truncated=True with next_offset==offset; why_new=prior log reader tests always ended active chunks on newlines or tested settled EOF; seam=none; no_claim=HTTP client polling loop (direct read_log_chunk pagination verification)
    def test_read_log_chunk_active_unterminated_eof_returns_truncated_false_no_loop(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "log-eof"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "logeof1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-le1",
            }
            runner.records["logeof1"] = rec
            log_path = runner.storage / "jobs" / "logeof1.log"

            # Case 1: "line1\npartial" on active job.
            log_path.write_text("line1\npartial", encoding="utf-8")
            r1 = runner.read_log_chunk("logeof1", offset=0, limit=4096)
            self.assertEqual(r1["chunk"], "line1\n")
            self.assertEqual(r1["next_offset"], 6)
            self.assertFalse(r1["truncated"])
            r2 = runner.read_log_chunk("logeof1", offset=6, limit=4096, generation=r1["generation"])
            self.assertEqual(r2["chunk"], "")
            self.assertEqual(r2["next_offset"], 6)
            self.assertFalse(r2["truncated"])

            # Case 2: 600-byte single unterminated first line on active job (bypasses <512 guard).
            log_path.write_text("A" * 600, encoding="utf-8")
            r3 = runner.read_log_chunk("logeof1", offset=0, limit=4096)
            self.assertEqual(r3["chunk"], "")
            self.assertEqual(r3["next_offset"], 0)
            self.assertFalse(r3["truncated"])

            # Case 3: Multi-chunk log with a line exceeding limit still paginates to EOF cleanly.
            log_path.write_text("head\n" + ("X" * 5000) + "\ntail\n", encoding="utf-8")
            off = 0
            gen = None
            steps = 0
            collected = []
            while True:
                res = runner.read_log_chunk("logeof1", offset=off, limit=4096, generation=gen)
                steps += 1
                self.assertLess(steps, 10, "pagination must terminate")
                collected.append(res["chunk"])
                off = res["next_offset"]
                gen = res["generation"]
                if not res["truncated"]:
                    break
            joined = "".join(collected)
            self.assertIn("head\n", joined)
            self.assertIn("[line truncated:", joined)
            self.assertIn("tail\n", joined)

    # Value: protects=storyboard.run and film.run check pause signal before calling invalidate_segments so completed paid clips are never deleted on pre-paused startup; fails_when=invalidate_segments unlinks clips/seg1.mp4 and sets reset_applied=True before exiting 75; why_new=prior redo pause tests paused inside drain_only, not with an active pause control signal before invalidation; seam=none; no_claim=live worker spawn (direct storyboard.run and film.run calls)
    def test_pre_pause_signal_skips_invalidate_segments_in_storyboard_and_film(self):
        from h3ref import control as h3_control
        from workbench import storyboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=2)
            out = root / "pre-pause-redo"
            (out / "inputs").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            clip1 = out / "clips" / "seg1.mp4"
            clip1.write_bytes(b"PAID-CLIP-1")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "none",
                "output_dir": str(out), "film": script, "redo": [1], "reset_applied": False, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            job = film.Job(out)
            job.put("segs", "0", file=str(clip1), cny=0.25, h3="h3-1")
            h3_control.write_control_file(out, {"action": "pause", "operation_id": "op-pr1"})

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-pr1"}, clear=False):
                with self.assertRaises(h3_control.JobPaused):
                    storyboard.run(dict(req))
            self.assertTrue(clip1.is_file())
            self.assertFalse(json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8")).get("reset_applied"))
            self.assertEqual(json.loads((out / "state.json").read_text(encoding="utf-8"))["segs"]["0"].get("cny"), 0.25)

            # Direct film.run with active should_pause callback also preserves clip1.
            with self.assertRaises(h3_control.JobPaused):
                film.run(out, out / "inputs" / "film.json", mode="none", redo=[1], should_pause=lambda: True)
            self.assertTrue(clip1.is_file())

    # Value: protects=corrupt/truncated JSON in state.json or inputs/*.json sets state_unreadable=True and never 500s GET /api/jobs/<id>, POST /pause, or POST /stop; fails_when=read_json raises JSONDecodeError inside read_context/snapshot/pause/stop; why_new=prior corrupt JSON test only tested non-dict JSON, not truncated invalid JSON across state.json and inputs/*.json with pause/stop; seam=none; no_claim=live worker termination (mocked stop_child)
    def test_corrupt_state_and_input_jsons_never_500_snapshot_pause_or_stop(self):
        from workbench import jobs
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text("RUNNINGHUB_API_KEY=rhkey\n", encoding="utf-8")
            app = create_app(root / ".workbench", env_file)
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "corrupt-film"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "frame", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }), encoding="utf-8")
            # Write truncated corrupt JSON across all auxiliary state files.
            for rel in ("state.json", "inputs/segment-edit.json", "inputs/prompt-rewrite.json",
                        "inputs/frame-edit.json", "inputs/review.json", "inputs/assembly.json"):
                (out / rel).write_text("{corrupt", encoding="utf-8")
            rec = {
                "id": "corj1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "frame", "operation_id": "op-cor1",
            }
            runner.records["corj1"] = rec
            runner.save(rec)

            # 1. GET /api/jobs/<id> returns 200 with state_unreadable=True, can_resume_video=False.
            r_get = client.get("/api/jobs/corj1?include_logs=0")
            self.assertEqual(r_get.status_code, 200, r_get.get_json())
            body_get = r_get.get_json()
            self.assertTrue(body_get["state_unreadable"])
            self.assertFalse(body_get["can_resume_video"])

            # 2. POST /api/jobs/<id>/pause succeeds (200) instead of 500 JSONDecodeError.
            r_pause = client.post("/api/jobs/corj1/pause", json={"operation_id": "op-cor1"}, headers={"X-Workbench": "1"})
            self.assertEqual(r_pause.status_code, 200, r_pause.get_json())
            self.assertEqual(r_pause.get_json()["status"], "pausing")

            # 3. POST /api/jobs/<id>/stop settles cleanly (200/202) instead of 500 JSONDecodeError.
            rs = jobs.RunState("op-cor1")
            runner._run_states["corj1"] = rs
            runner.children["corj1"] = mock.Mock(pid=54321)

            def _kill_and_settle(_ch):
                with runner.lock:
                    rec["status"] = "stopped"
                    runner.children.pop("corj1", None)
                    rs.outcome = jobs.RunOutcome("corj1", "stopped", "op-cor1")
                    rs.event.set()

            with mock.patch.object(jobs, "stop_child", side_effect=_kill_and_settle):
                r_stop = client.post("/api/jobs/corj1/stop", json={"operation_id": "op-cor1"}, headers={"X-Workbench": "1"})
            self.assertEqual(r_stop.status_code, 200, r_stop.get_json())
            self.assertEqual(r_stop.get_json()["status"], "stopped")

    # Value: protects=retrieve_only from rewrite_segment preserves review.dirty_segments for the next normal resume and drain_only never clears dirty_segments on zero exit; fails_when=next normal resume runs pipeline without redo, assembles stale clips, and wipes dirty_segments; why_new=prior dirty_segments test only tested direct operation='pipeline' with redo already on request.json; seam=none; no_claim=live ffmpeg assembly (mocked runner.launch)
    def test_retrieve_only_from_rewrite_segment_preserves_dirty_segments_on_next_resume(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            script = _sample_film(root, shots=6)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            out = root / "dirty-rw"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            for seg_obj in film.plan(script["shots"]):
                for pic_obj in film.refs(script, seg_obj, "shot"):
                    if pic_obj["kind"] == "frame":
                        (out / "frames" / f"s{seg_obj['idx'] + 1}-{pic_obj['shot'] + 1}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out / "clips" / "seg1.mp4").write_bytes(b"SEG1")
            (out / "clips" / "seg2.mp4").write_bytes(b"STALE-SEG2")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "rewrite_segment", "segment": 1,
                "frames": "shot", "output_dir": str(out), "film": script, "lang": "en",
            }), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"file": str(out / "clips" / "seg1.mp4"), "cny": 0.1},
                    "1": {"file": str(out / "clips" / "seg2.mp4"), "cny": 0.1},
                    "2": {"task": "rh-seg3-live", "provider": "runninghub", "h3": "h3-3"},
                },
            }), encoding="utf-8")
            rec = {
                "id": "drw1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "rewrite_segment", "operation_id": "op-drw1",
            }
            runner.records["drw1"] = rec
            runner.save(rec)
            rev_ver = runner.snapshot("drw1", include_logs=False)["review"]["version"]
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_ver, "dirty_segments": [2]}), encoding="utf-8"
            )

            # 1. retrieve_only routes rewrite_segment -> pipeline with drain_no_assemble=True.
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(runner, "launch"):
                runner.resume("drw1", {"RUNNINGHUB_API_KEY": "rhkey"}, intent="retrieve_only", operation_id="op-drw1")
            req_after_drain = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_after_drain["operation"], "pipeline")
            self.assertTrue(req_after_drain["drain_no_assemble"])
            self.assertEqual(json.loads((out / "inputs" / "review.json").read_text(encoding="utf-8"))["dirty_segments"], [2])

            # 2. Simulate seg 3 finishing and job pausing; next normal resume MUST repopulate redo=[2], reset_applied=False!
            (out / "clips" / "seg3.mp4").write_bytes(b"SEG3")
            (out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"file": str(out / "clips" / "seg1.mp4"), "cny": 0.1},
                    "1": {"file": str(out / "clips" / "seg2.mp4"), "cny": 0.1},
                    "2": {"file": str(out / "clips" / "seg3.mp4"), "cny": 0.1, "h3": "h3-3"},
                },
            }), encoding="utf-8")
            rec["status"] = "paused"
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(runner, "launch"):
                runner.resume("drw1", {"RUNNINGHUB_API_KEY": "rhkey", "LLM_API_KEY": "llmkey"}, operation_id=rec["operation_id"])
            req_after_normal = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_after_normal["operation"], "pipeline")
            self.assertEqual(req_after_normal.get("redo"), [2])
            self.assertFalse(req_after_normal.get("reset_applied"))
            self.assertNotIn("drain_only", req_after_normal)

    # Value: protects=retrieve_only rejects unroutable operation='frame' (submission_unknown/corrupt) and operation='assemble' (unapplied staged segment) and _compute_recovery_action does not loop retrieve_only; fails_when=can_drain_pipeline checks global task_pending and spawns crashing/no-op worker; why_new=prior retrieve_only tests only tested routable frame-edit states; seam=none; no_claim=live worker spawn
    def test_retrieve_only_rejects_unroutable_frame_and_assemble_ops(self):
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            script = _sample_film(root, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0

            # Case 1: operation='frame' with submission_unknown=True (no task) + seg 2 task_pending=True.
            out_f = root / "unrout-frame"
            (out_f / "inputs").mkdir(parents=True)
            (out_f / "frames").mkdir(parents=True)
            for fk in ("s1-1", "s1-2", "s2-1", "s2-2"):
                (out_f / "frames" / f"{fk}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out_f / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_f / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "frame", "frames": "shot",
                "output_dir": str(out_f), "film": script, "lang": "en",
            }), encoding="utf-8")
            (out_f / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "p", "task": None, "submission_unknown": True, "applied": False,
            }), encoding="utf-8")
            (out_f / "state.json").write_text(json.dumps({
                "frames": {}, "segs": {"1": {"task": "rh-live", "provider": "runninghub"}},
            }), encoding="utf-8")
            runner.records["unf1"] = {
                "id": "unf1", "kind": "film", "demo": False, "output_dir": str(out_f),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frame", "operation_id": "op-unf1",
            }
            runner.save(runner.records["unf1"])
            snap_f = runner.snapshot("unf1", include_logs=False)
            self.assertNotEqual(snap_f["recovery_action"], "retrieve_only")
            with self.assertRaises(jobs.InputError):
                runner.resume("unf1", {"RUNNINGHUB_API_KEY": "rhkey"}, intent="retrieve_only", operation_id="op-unf1")

            # Case 2: operation='assemble' with unapplied segment-edit.json staged task_unresolved + seg 2 task_pending=True.
            out_a = root / "unrout-asm"
            (out_a / "inputs" / "segment-rev1").mkdir(parents=True)
            (out_a / "frames").mkdir(parents=True)
            for fk in ("s1-1", "s1-2", "s2-1", "s2-2"):
                (out_a / "frames" / f"{fk}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out_a / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_a / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "assemble", "frames": "shot",
                "output_dir": str(out_a), "film": script, "lang": "en",
            }), encoding="utf-8")
            (out_a / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "previous": {},
            }), encoding="utf-8")
            (out_a / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({
                "segs": {"0": {"task": "rh-staged-1", "provider": "runninghub"}},
            }), encoding="utf-8")
            (out_a / "state.json").write_text(json.dumps({
                "frames": {}, "segs": {"1": {"task": "rh-live-2", "provider": "runninghub"}},
            }), encoding="utf-8")
            runner.records["una1"] = {
                "id": "una1", "kind": "film", "demo": False, "output_dir": str(out_a),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "assemble", "operation_id": "op-una1",
            }
            runner.save(runner.records["una1"])
            rev_ver_a = runner.snapshot("una1", include_logs=False)["review"]["version"]
            (out_a / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_ver_a, "dirty_segments": []}), encoding="utf-8"
            )
            snap_a = runner.snapshot("una1", include_logs=False)
            self.assertNotEqual(snap_a["recovery_action"], "retrieve_only")
            with self.assertRaises(jobs.InputError):
                runner.resume("una1", {"RUNNINGHUB_API_KEY": "rhkey"}, intent="retrieve_only", operation_id="op-una1")

    # Value: protects=prepare_downgrade blocks live POSIX interrupted process group, ignores recycled self-PID, blocks corrupt state on interrupted/failed film jobs, and blocks offline non-succeeded unsettled films; fails_when=prepare_downgrade omits _posix_group_alive, self-blocks on os.getpid(), or skips unreadable check for interrupted films; why_new=prior downgrade tests only checked paused/stopped jobs with worker.lock; seam=none; no_claim=Win32 OpenProcess (mocked os.name, _posix_group_alive, process_alive)
    def test_prepare_downgrade_posix_orphan_group_self_pid_and_interrupted_unreadable(self):
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. POSIX interrupted job with live process group blocks downgrade.
            st1 = root / "st1"
            (st1 / "jobs").mkdir(parents=True)
            out1 = root / "o1"
            (out1 / "inputs").mkdir(parents=True)
            (st1 / "jobs" / "intlive.json").write_text(json.dumps({
                "id": "intlive", "kind": "one", "demo": False, "output_dir": str(out1),
                "status": "interrupted", "pid": 88888,
            }), encoding="utf-8")
            (st1 / "jobs" / "p1.json").write_text(json.dumps({
                "id": "p1", "kind": "one", "demo": False, "output_dir": str(out1),
                "status": "paused",
            }), encoding="utf-8")
            with mock.patch.object(pd.os, "name", "posix"), \
                 mock.patch.object(pd, "worker_locked", return_value=False), \
                 mock.patch.object(pd, "_posix_group_alive", side_effect=lambda p: p == 88888):
                count, ids, blockers = pd.prepare_downgrade(st1)
            self.assertEqual(count, 0)
            self.assertTrue(any("88888" in b for b in blockers))

            # 2. Paused job without worker.lock whose recycled pid == os.getpid() does NOT self-block,
            #    while another live pid DOES block.
            st2 = root / "st2"
            (st2 / "jobs").mkdir(parents=True)
            (st2 / "jobs" / "winself.json").write_text(json.dumps({
                "id": "winself", "kind": "one", "demo": False, "output_dir": str(out1),
                "status": "paused", "pid": os.getpid(),
            }), encoding="utf-8")
            with mock.patch.object(pd, "worker_locked", return_value=False), \
                 mock.patch.object(pd, "process_alive", return_value=True):
                count2, ids2, blockers2 = pd.prepare_downgrade(st2, dry_run=True)
            self.assertEqual(blockers2, [])
            self.assertEqual(count2, 1)
            self.assertEqual(ids2, ["winself"])

            (st2 / "jobs" / "otherlive.json").write_text(json.dumps({
                "id": "otherlive", "kind": "one", "demo": False, "output_dir": str(out1),
                "status": "paused", "pid": os.getpid() + 100000,
            }), encoding="utf-8")
            with mock.patch.object(pd, "worker_locked", return_value=False), \
                 mock.patch.object(pd, "process_alive", return_value=True):
                count2b, _, blockers2b = pd.prepare_downgrade(st2, dry_run=True)
            self.assertEqual(count2b, 0)
            self.assertTrue(any("otherlive" in b for b in blockers2b))

            # 3. Interrupted film job with corrupt state.json blocks downgrade.
            st3 = root / "st3"
            (st3 / "jobs").mkdir(parents=True)
            out3 = root / "o3"
            (out3 / "inputs").mkdir(parents=True)
            (out3 / "state.json").write_text("{bad json", encoding="utf-8")
            (st3 / "jobs" / "intbad.json").write_text(json.dumps({
                "id": "intbad", "kind": "film", "demo": False, "output_dir": str(out3),
                "status": "interrupted",
            }), encoding="utf-8")
            count3, _, blockers3 = pd.prepare_downgrade(st3)
            self.assertEqual(count3, 0)
            self.assertTrue(any("unreadable" in b for b in blockers3))

            # 4. Offline non-succeeded film job with has_unsettled_tasks=True blocks downgrade.
            st4 = root / "st4"
            (st4 / "jobs").mkdir(parents=True)
            (st4 / "jobs" / "offint.json").write_text(json.dumps({
                "id": "offint", "kind": "film", "demo": False, "output_dir": str(root / "missing-o4"),
                "status": "interrupted", "has_unsettled_tasks": True,
            }), encoding="utf-8")
            count4, _, blockers4 = pd.prepare_downgrade(st4)
            self.assertEqual(count4, 0)
            self.assertTrue(any("missing or offline" in b for b in blockers4))

    # Value: protects=direct CLI cmd_one and film.run hold inputs/worker.lock exclusively for their full execution lifetime on POSIX; fails_when=_posix_worker_lock_path unlocks immediately before reading state.json allowing concurrent duplicate paid submissions; why_new=prior lock tests only verified refusing an already-held workbench lock, never holding the lock during direct CLI execution; seam=none; no_claim=Windows advisory locking (POSIX fcntl.flock)
    @unittest.skipIf(os.name == "nt", "POSIX fcntl.flock test")
    def test_direct_cli_one_and_film_hold_posix_worker_lock_until_exit(self):
        import argparse
        import importlib.util
        from workbench import jobs

        spec = importlib.util.spec_from_file_location("h3ref_cli_lock_mod", ROOT / "h3ref.py")
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Direct CLI `one` holds inputs/worker.lock throughout polling.
            out_one = root / "cli-one-lock"
            out_one.mkdir()
            prompt_file = root / "p.txt"
            prompt_file.write_text("walk", encoding="utf-8")
            img = root / "c.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            (out_one / "state.json").write_text(json.dumps({"task": "rh-1", "provider": "runninghub", "h3": "h3 text"}), encoding="utf-8")
            locked_during_one = {"held": False, "reenter_blocked": False}

            def fake_poll_one(task_id):
                locked_during_one["held"] = jobs.worker_locked(str(out_one))
                try:
                    with film.hold_posix_worker_lock(out_one):
                        pass
                except RuntimeError:
                    locked_during_one["reenter_blocked"] = True
                return {"state": "done", "url": "https://example.invalid/c.mp4", "cny": 0.1, "run_seconds": 5}

            def fake_dl(url, dest, **kw):
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"CLIP")

            ns = argparse.Namespace(
                out=str(out_one), prompt=str(prompt_file), image=[str(img)],
                seconds=5, aspect="9:16", seed=None, check=False,
            )
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": ""}, clear=False), \
                 mock.patch.object(cli_mod.rh, "poll", side_effect=fake_poll_one), \
                 mock.patch.object(cli_mod.http, "download", side_effect=fake_dl), \
                 mock.patch.object(cli_mod.media, "duration", return_value=5.0):
                cli_mod.cmd_one(ns)
            self.assertTrue(locked_during_one["held"])
            self.assertTrue(locked_during_one["reenter_blocked"])
            self.assertFalse(jobs.worker_locked(str(out_one)))

            # 2. Direct `film.run` holds inputs/worker.lock throughout execution and releases on exit.
            out_film = root / "cli-film-lock"
            out_film.mkdir()
            script = _sample_film(root, shots=2)
            fpath = root / "film.json"
            fpath.write_text(json.dumps(script), encoding="utf-8")
            locked_during_film = {"held": False}

            def fake_stage_frames(*a, **kw):
                locked_during_film["held"] = jobs.worker_locked(str(out_film))
                return ["s1-1"]  # Stop early cleanly after checking lock.

            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": ""}, clear=False), \
                 mock.patch.object(film, "stage_frames", side_effect=fake_stage_frames):
                film.run(out_film, fpath, mode="shot")
            self.assertTrue(locked_during_film["held"])
            self.assertFalse(jobs.worker_locked(str(out_film)))

    # Value: protects=missing output_dir/corrupt request.json returns typed InputError (never 500) on resume and sets can_resume_video=False for kind='one'; _compute_disk_summary tolerates iterdir OSError; _run_drive_auth discards oversized lines while detecting boundary-spanning prompt; unsettled_tasks marks non-dict staged segs unreadable and zero-exit+stopping syncs completed report; fails_when=unhandled FileNotFoundError/JSONDecodeError/OSError causes HTTP 500 or drive auth hangs on 64KB prompt boundary; why_new=none of these boundary conditions were exercised in prior tests; seam=none; no_claim=live Colab drive auth (simulated pipe stream)
    def test_resume_missing_dir_disk_summary_oserror_drive_auth_and_staged_unreadable(self):
        import io
        from h3ref import colab_runtime
        from workbench import jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            # 1. kind='one' with missing output_dir advertises can_resume_video=False and raises typed InputError on resume.
            rec_miss = {
                "id": "onemiss1", "kind": "one", "demo": False, "output_dir": str(root / "no-such-dir"),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-om1",
            }
            runner.records["onemiss1"] = rec_miss
            runner.save(rec_miss)
            snap_miss = runner.snapshot("onemiss1", include_logs=False)
            self.assertFalse(snap_miss["can_resume_video"])
            self.assertIsNone(snap_miss["recovery_action"])
            with self.assertRaises(jobs.InputError) as e_miss:
                runner.resume("onemiss1", {}, operation_id="op-om1")
            self.assertEqual(e_miss.exception.key, "job_output_dir_missing")

            # 2. Corrupt inputs/request.json raises typed InputError('job_prefill_corrupt') instead of JSONDecodeError.
            out_badreq = root / "bad-req"
            (out_badreq / "inputs").mkdir(parents=True)
            (out_badreq / "inputs" / "request.json").write_text("{broken", encoding="utf-8")
            rec_br = {**rec_miss, "id": "badreq1", "output_dir": str(out_badreq), "operation_id": "op-br1"}
            runner.records["badreq1"] = rec_br
            runner.save(rec_br)
            with self.assertRaises(jobs.InputError) as e_br:
                runner.resume("badreq1", {}, operation_id="op-br1")
            self.assertEqual(e_br.exception.key, "job_prefill_corrupt")

            # 3. _compute_disk_summary tolerates OSError from frames_dir.iterdir() instead of 500ing summaries().
            out_io = root / "iter-err"
            (out_io / "frames").mkdir(parents=True)
            rec_io = {**rec_miss, "id": "iterio1", "kind": "film", "output_dir": str(out_io), "operation_id": "op-io1"}
            with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
                summ = runner._compute_disk_summary(rec_io)
            self.assertTrue(summ["state_unreadable"])

            # 4. unsettled_tasks marks non-dict staged_state['segs'] as unreadable=True.
            out_st = root / "staged-bad"
            (out_st / "inputs" / "segment-rev1").mkdir(parents=True)
            (out_st / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "previous": {},
            }), encoding="utf-8")
            (out_st / "inputs" / "segment-rev1" / "state.json").write_text('{"segs": []}', encoding="utf-8")
            _, unreadable_st = jobs.unsettled_tasks(out_st, "film")
            self.assertTrue(unreadable_st)

            # 5. _run_drivemount_once discards oversized chunks after first truncation and detects prompt straddling boundary.
            prompt_str = "Press Enter after you have granted access"
            # Line 1: 3x limit without newline -> must emit ONLY 1 [truncated].
            # Line 2: prompt starts 10 chars before limit so it straddles the truncation boundary.
            line1 = ("X" * 200) + "\n"
            line2 = ("Z" * (64 - 10)) + prompt_str + "\n"
            stream_data = line1 + line2
            mgr = colab_runtime.ColabRuntimeManager(root / "rt-state")
            mgr.drive_auth_timeout = 2.0
            st_slot = mgr._slot("primary")
            seen_awaiting = {"ok": False}
            poll_calls = {"n": 0}

            def _fake_poll():
                poll_calls["n"] += 1
                if st_slot.active_state == "awaiting_drive_auth":
                    seen_awaiting["ok"] = True
                    st_slot.drive_ack_event.set()
                    return 0
                if poll_calls["n"] > 40:
                    return 0
                return None

            fake_proc = mock.Mock()
            fake_proc.stdout = io.StringIO(stream_data)
            fake_proc.stdin = mock.Mock()
            fake_proc.poll.side_effect = _fake_poll
            fake_proc.wait.return_value = 0
            fake_proc.returncode = 0
            with mock.patch.object(colab_runtime, "MAX_READER_LINE_BYTES", 64), \
                 mock.patch.object(colab_runtime.subprocess, "Popen", return_value=fake_proc):
                rc_dm, out_dm, timed_out_dm = mgr._run_drivemount_once(
                    "colab", "oauth", "sess-1", {"H3_LANG": "en"}, slot="primary"
                )
            self.assertEqual(rc_dm, 0)
            self.assertFalse(timed_out_dm)
            self.assertTrue(seen_awaiting["ok"])
            self.assertEqual(out_dm.count("[truncated]"), 2)
            self.assertIn(prompt_str, out_dm)

            # 6. Zero-exit during concurrent stopping still syncs completed clip report.md while settling 'stopped'.
            out_z = root / "zero-stop"
            (out_z / "inputs").mkdir(parents=True)
            (out_z / "clip.mp4").write_bytes(b"DONE-CLIP")
            (out_z / "state.json").write_text(json.dumps({"cny": 0.33, "run_s": 12.0}), encoding="utf-8")
            rec_z = {
                "id": "zstop1", "kind": "one", "demo": False, "output_dir": str(out_z),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-z1",
            }
            runner.records["zstop1"] = rec_z
            req_z = {"kind": "one", "demo": False, "operation": "pipeline", "output_dir": str(out_z), "seconds": 5, "aspect": "9:16", "images": []}
            rs_z = jobs.RunState("op-z1")
            runner._run_states["zstop1"] = rs_z
            fake_child_z = mock.Mock(pid=61234, stdout=io.StringIO("done\n"))

            def _wait_then_stop():
                with runner.lock:
                    rec_z["status"] = "stopping"
                return 0

            fake_child_z.wait.side_effect = _wait_then_stop
            with mock.patch.object(jobs.subprocess, "Popen", return_value=fake_child_z), \
                 mock.patch.object(jobs, "stop_child"), \
                 mock.patch.object(jobs, "stop_posix_descendants_on_exit"):
                runner.run(rec_z, req_z, {}, rs_z)
            self.assertEqual(rec_z["status"], "stopped")
            self.assertTrue((out_z / "report.md").is_file())

    # Value: protects=h3ref/media.py last_frame atomic temp-file staging, preservation of pre-existing valid tail frame on extraction failure, and tmp cleanup; fails_when=last_frame unlinks existing out before ffmpeg succeeds, fails to atomically replace out from .tmp.jpg, or leaves hidden .tmp.jpg files behind; why_new=the only existing last_frame test (test_dual_llm_and_security.py:541) writes directly to out_tail rather than args[-1] tmp and never tests atomic staging or failure preservation; seam=none; no_claim=real ffmpeg video decoding (mocked media.ff; unit only)
    def test_last_frame_atomic_staging_preserves_existing_on_failure_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "seg1.mp4"
            video.write_bytes(b"FAKE-MP4")
            out = root / "clips" / "seg1-last.jpg"
            expected_tmp = out.with_name(f".{out.name}.tmp.jpg")

            # 1. Staging path writes to .<name>.tmp.jpg, retries past 0-byte output, atomically replaces out, and leaves no tmp file.
            seen_targets = []

            def fake_ff_stage(*args):
                offset = args[args.index("-sseof") + 1]
                target = Path(args[-1])
                seen_targets.append((offset, target))
                if offset == "-0.15":
                    target.write_bytes(b"")
                else:
                    target.write_bytes(b"VALID-JPEG-V1")

            with mock.patch.object(media, "ff", side_effect=fake_ff_stage):
                res = media.last_frame(video, out)
            self.assertEqual(res, out)
            self.assertEqual([o for o, _ in seen_targets], ["-0.15", "-0.5"])
            self.assertTrue(all(t == expected_tmp for _, t in seen_targets))
            self.assertEqual(out.read_bytes(), b"VALID-JPEG-V1")
            self.assertFalse(expected_tmp.exists())

            # 2. Failure across all 4 offsets preserves pre-existing valid out and cleans up tmp.
            def fake_ff_empty(*args):
                Path(args[-1]).write_bytes(b"")

            with mock.patch.object(media, "ff", side_effect=fake_ff_empty):
                with self.assertRaises(RuntimeError):
                    media.last_frame(video, out)
            self.assertEqual(out.read_bytes(), b"VALID-JPEG-V1")
            self.assertFalse(expected_tmp.exists())

            # 3. Mid-extraction exception cleans up partial tmp and keeps existing out intact.
            def fake_ff_crash(*args):
                Path(args[-1]).write_bytes(b"PARTIAL")
                raise RuntimeError("ffmpeg crashed")

            with mock.patch.object(media, "ff", side_effect=fake_ff_crash):
                with self.assertRaises(RuntimeError):
                    media.last_frame(video, out)
            self.assertEqual(out.read_bytes(), b"VALID-JPEG-V1")
            self.assertFalse(expected_tmp.exists())


class ShipReviewPass1FinalRegressionsTest(unittest.TestCase):
    """Red-first regression suite for Pass 1 specialist-batched and red-team findings."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=workbench/segments.py attempt_record and artifact_context rejecting revision path traversal and non-int segment numbers without HTTP 500; fails_when=crafted revision traverses outside inputs/ or malformed segment-edit.json raises KeyError/TypeError; why_new=prior tests only checked valid revision strings and truncated JSON text; seam=none; no_claim=filesystem ACL permissions beyond resolved-path and regex checks
    def test_segment_edit_invalid_revision_traversal_and_non_int_number_degrade_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            outside = root / "outside-victim"
            outside.mkdir()
            (outside / "state.json").write_text(json.dumps({"segs": {"0": {"task": "leaked-outside-task"}}}), encoding="utf-8")

            out = root / "job-seg-sec"
            (out / "inputs" / "segment-rev1").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "frames": "shot", "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "segsec1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-sec",
            }
            runner.records["segsec1"] = rec
            runner.save(rec)

            # 1. Path traversal revision must not read outside state.json and must mark state_unreadable.
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "rev1/../../../outside-victim", "applied": False}),
                encoding="utf-8",
            )
            ctx = segments.read_context({"output_dir": str(out)})
            pend, staged = segments.attempt_record(req, ctx, 1)
            self.assertEqual((pend, staged), ({}, {}))
            self.assertTrue(ctx.get("state_unreadable"))
            r1 = client.get("/api/jobs/segsec1?include_logs=0", headers=headers)
            self.assertEqual(r1.status_code, 200, r1.get_data(as_text=True))
            self.assertTrue(r1.get_json()["state_unreadable"])
            self.assertNotIn("leaked-outside-task", r1.get_data(as_text=True))

            # 2. Missing revision or non-int number must degrade to 200 with state_unreadable=True, never 500.
            for bad_edit in (
                {"number": 1, "applied": False},
                {"number": "1", "revision": "rev1", "applied": False},
                {"number": True, "revision": "rev1", "applied": False},
            ):
                (out / "inputs" / "segment-edit.json").write_text(json.dumps(bad_edit), encoding="utf-8")
                resp = client.get("/api/jobs/segsec1?include_logs=0", headers=headers)
                self.assertEqual(resp.status_code, 200, (bad_edit, resp.get_data(as_text=True)))
                self.assertTrue(resp.get_json()["state_unreadable"], bad_edit)

            # 3. artifact_context with publishing=True and non-int number must not raise TypeError.
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"publishing": True, "number": "bad", "applied": False}),
                encoding="utf-8",
            )
            art_ctx = segments.artifact_context(out)
            self.assertIsInstance(art_ctx, dict)

    # Value: protects=Jobs.resume(intent='retrieve_only') and _compute_recovery_action accepting unapplied generated/publishing segment-edit and downloaded frame-edit so paid downloaded outputs are never deadlocked against DELETE 400; fails_when=early retrieve_only gate rejects with 400 resume_retrieve_none before reaching lines 2628-2652; why_new=prior retrieve_only tests only covered task_pending=True before download completed; seam=none; no_claim=live remote provider download (mocked launch)
    def test_retrieve_only_accepts_generated_publishing_segment_edit_and_downloaded_frame_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)

            # 1. Stopped segment job with generated+publishing segment-edit and staged file+cny.
            out_seg = root / "seg-pub"
            staged_dir = out_seg / "inputs" / "segment-revpub1"
            staged_dir.mkdir(parents=True)
            (out_seg / "frames").mkdir(parents=True)
            from PIL import Image
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#224466").save(out_seg / "frames" / f"{key}.png")
            (out_seg / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req_seg = {
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "segment_revision": "revpub1", "frames": "shot",
                "output_dir": str(out_seg), "film": script, "lang": "en",
            }
            (out_seg / "inputs" / "request.json").write_text(json.dumps(req_seg), encoding="utf-8")
            (out_seg / "state.json").write_text(json.dumps({
                "frames": {
                    "s1-1": {"file": str(out_seg / "frames" / "s1-1.png"), "prompt": "p1"},
                    "s1-2": {"file": str(out_seg / "frames" / "s1-2.png"), "prompt": "p2"},
                },
                "segs": {},
            }), encoding="utf-8")
            # Confirm review so review_required does not block segment op.
            sb = storyboard.view(req_seg, runner.artifacts({"id": "segpub", "output_dir": str(out_seg)}, segments.read_context({"output_dir": str(out_seg)})), False, "segpub")
            rev_info = storyboard.review_status(req_seg, sb)
            (out_seg / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_info["version"], "dirty_segments": []}),
                encoding="utf-8",
            )
            staged_clip = staged_dir / "clips" / "seg1.mp4"
            staged_clip.parent.mkdir(parents=True)
            staged_clip.write_bytes(b"MP4")
            (staged_dir / "state.json").write_text(
                json.dumps({"segs": {"0": {"task": "rh-done-1", "file": str(staged_clip), "cny": 0.12}}}),
                encoding="utf-8",
            )
            (out_seg / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revpub1", "generated": True, "publishing": True, "applied": False}),
                encoding="utf-8",
            )
            rec_seg = {
                "id": "segpub", "kind": "film", "demo": False, "output_dir": str(out_seg),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-sp",
            }
            runner.records["segpub"] = rec_seg
            runner.save(rec_seg)

            r_del = client.delete("/api/jobs/segpub", headers=headers)
            self.assertEqual(r_del.status_code, 400)
            self.assertEqual(r_del.get_json()["code"], "job_delete_unsettled_tasks")
            snap_seg = client.get("/api/jobs/segpub?include_logs=0", headers=headers).get_json()
            self.assertEqual(snap_seg["recovery_action"], "retrieve_only")

            launched_seg = []
            with mock.patch("workbench.jobs.preflight"), \
                 mock.patch.object(runner, "launch", side_effect=lambda r, rq, e: launched_seg.append(dict(rq))):
                r_res = client.post("/api/jobs/segpub/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(r_res.status_code, 200, r_res.get_data(as_text=True))
            self.assertEqual(len(launched_seg), 1)
            self.assertTrue(launched_seg[0].get("drain_only"))
            self.assertEqual(launched_seg[0].get("operation"), "segment")
            rec_seg["status"] = "succeeded"
            runner.save(rec_seg)

            # 2. Stopped frame job with downloaded=True, task=None, applied=False.
            out_fr = root / "fr-dl"
            (out_fr / "inputs").mkdir(parents=True)
            (out_fr / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req_fr = {
                "kind": "film", "demo": False, "operation": "frame",
                "frames": "shot", "output_dir": str(out_fr), "film": script, "lang": "en",
            }
            (out_fr / "inputs" / "request.json").write_text(json.dumps(req_fr), encoding="utf-8")
            (out_fr / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_fr / "inputs" / "frame-edit.json").write_text(
                json.dumps({"key": "s1-1", "prompt": "edited", "downloaded": True, "task": None, "applied": False}),
                encoding="utf-8",
            )
            rec_fr = {
                "id": "frdl1", "kind": "film", "demo": False, "output_dir": str(out_fr),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "frame", "operation_id": "op-fr",
            }
            runner.records["frdl1"] = rec_fr
            runner.save(rec_fr)

            r_del_fr = client.delete("/api/jobs/frdl1", headers=headers)
            self.assertEqual(r_del_fr.status_code, 400)
            self.assertEqual(r_del_fr.get_json()["code"], "job_delete_unsettled_tasks")
            snap_fr = client.get("/api/jobs/frdl1?include_logs=0", headers=headers).get_json()
            self.assertEqual(snap_fr["recovery_action"], "retrieve_only")

            launched_fr = []
            with mock.patch("workbench.jobs.preflight"), \
                 mock.patch.object(runner, "launch", side_effect=lambda r, rq, e: launched_fr.append(dict(rq))):
                r_res_fr = client.post("/api/jobs/frdl1/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(r_res_fr.status_code, 200, r_res_fr.get_data(as_text=True))
            self.assertEqual(len(launched_fr), 1)
            self.assertTrue(launched_fr[0].get("drain_only"))
            self.assertEqual(launched_fr[0].get("operation"), "frame")

    # Value: protects=Jobs._snapshot and storyboard.frame_records filtering non-dict entries inside state.json['frames'] so corrupt entries degrade to state_unreadable=True instead of HTTP 500; fails_when=string or int value inside state.json['frames'] raises AttributeError on GET /api/jobs/<id>; why_new=prior corrupt-JSON test only covered truncated text rather than wrong value types inside frames dict; seam=none; no_claim=repair of corrupted state.json file contents
    def test_non_dict_frame_entry_in_state_json_degrades_without_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            out = root / "bad-frame-entry"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {"s1-1": "corrupt-str"}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "bf1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-bf1",
            }
            runner.records["bf1"] = rec
            runner.save(rec)

            self.assertEqual(storyboard.frame_records(req), {})
            resp = client.get("/api/jobs/bf1?include_logs=0", headers=headers)
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            body = resp.get_json()
            self.assertTrue(body["state_unreadable"])
            self.assertFalse(body["can_resume_video"])

    # Value: protects=Jobs.create stripping internal server-only keys (drain_only, _reconciled_segs, _segment_preparation, _restore_operation) BEFORE inputs.validate() so live POST /api/jobs cannot bypass image validation or cause 500s; fails_when=client-supplied drain_only=True bypasses missing-image checks or _reconciled_segs='bad' triggers HTTP 500; why_new=prior tests never passed internal control flags in POST /api/jobs; seam=none; no_claim=rate limiting on /api/jobs
    def test_create_job_ignores_client_drain_only_and_internal_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            with mock.patch("workbench.jobs.preflight"), mock.patch.object(runner, "launch") as mock_launch:
                # 1. kind='one' live with images=[] and client drain_only=True must be rejected 400.
                r1 = client.post("/api/jobs", json={
                    "kind": "one", "demo": False, "prompt": "a test clip", "seconds": 5,
                    "aspect": "9:16", "images": [], "drain_only": True, "output_dir": str(root / "one-bypass"),
                }, headers=headers)
                self.assertEqual(r1.status_code, 400, r1.get_data(as_text=True))

                # 2. kind='film' live with missing cast image + drain_only + _reconciled_segs + _restore_operation must be rejected 400 (not 201 or 500).
                r2 = client.post("/api/jobs", json={
                    "kind": "film", "demo": False, "drain_only": True, "output_dir": str(root / "film-bypass"),
                    "_reconciled_segs": "bad", "_restore_operation": "frame",
                    "film": {
                        "title": "Bypass Test", "aspect": "9:16", "look": "cinematic", "setting": "room",
                        "cast": [{"name": "Alice", "look": "coat", "picture": str(root / "nonexistent.png")}],
                        "shots": [{"start": 0.0, "end": 5.0, "camera": "medium", "action": "stands", "line": ""}],
                    },
                }, headers=headers)
                self.assertEqual(r2.status_code, 400, r2.get_data(as_text=True))
                mock_launch.assert_not_called()

    # Value: protects=Jobs._prepare_resume(intent='retrieve_only') and _compute_recovery_action draining in-flight paid segments after an unaffected frame edit transitions status to 'succeeded'; fails_when=status=='succeeded' on operation='frame' rejects retrieve_only with 400 resume and hides recovery_action while DELETE blocks 400; why_new=prior retrieve_only tests only started from paused/stopped status, not succeeded frame edits; seam=none; no_claim=live remote video polling (mocked launch)
    def test_retrieve_only_drains_inflight_segment_after_succeeded_frame_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=4)
            # Make 2 segments by using 8s shots (0-8, 8-16) or 4x4s = 16s -> 2 segments.
            out = root / "stranded-seg"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "frame", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            from PIL import Image
            planned_segs = film.plan(script["shots"])
            self.assertGreaterEqual(len(planned_segs), 2)
            frames_state = {}
            for seg in planned_segs:
                for ref in film.refs(script, seg, "shot"):
                    if ref["kind"] == "frame":
                        key = f"s{seg['idx'] + 1}-{ref['shot'] + 1}"
                        fpath = out / "frames" / f"{key}.png"
                        Image.new("RGB", (64, 64), "#113355").save(fpath)
                        frames_state[key] = {"file": str(fpath), "prompt": key}
            (out / "state.json").write_text(json.dumps({
                "frames": frames_state,
                "segs": {"0": {"task": "rh-paid-seg1-999", "provider": "runninghub", "h3": "saved"}},
            }), encoding="utf-8")
            (out / "inputs" / "frame-edit.json").write_text(
                json.dumps({"key": "s2-1", "prompt": "updated", "applied": True}),
                encoding="utf-8",
            )
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": "old-ver", "dirty_segments": [2]}),
                encoding="utf-8",
            )
            rec = {
                "id": "stranded1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frame", "operation_id": "op-str1",
            }
            runner.records["stranded1"] = rec
            runner.save(rec)

            snap = client.get("/api/jobs/stranded1?include_logs=0", headers=headers).get_json()
            self.assertTrue(snap["has_unsettled_tasks"])
            self.assertTrue(snap["segments"][0]["task_pending"])
            self.assertEqual(snap["recovery_action"], "retrieve_only")
            self.assertEqual(client.delete("/api/jobs/stranded1", headers=headers).status_code, 400)

            launched = []
            with mock.patch("workbench.jobs.preflight"), \
                 mock.patch.object(runner, "launch", side_effect=lambda r, rq, e: launched.append(dict(rq))):
                r_res = client.post("/api/jobs/stranded1/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(r_res.status_code, 200, r_res.get_data(as_text=True))
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0]["operation"], "pipeline")
            self.assertTrue(launched[0]["drain_only"])
            self.assertTrue(launched[0]["drain_no_assemble"])

    # Value: protects=workbench/storyboard.py review_state/plan/character_references and Jobs._snapshot/_safe_control_snapshot/stop degrading gracefully on non-list redo and truncated film.json without HTTP 500; fails_when=redo=123 or truncated inputs/film.json raises TypeError/JSONDecodeError returning 500 on GET or POST /pause|/stop; why_new=prior corrupt-JSON test did not corrupt inputs/film.json or put non-list redo in request.json; seam=none; no_claim=automatic repair of corrupted JSON files
    def test_corrupt_film_json_and_non_list_redo_degrade_without_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)

            # 1. Truncated inputs/film.json -> GET returns 200 with state_unreadable=True, can_resume_video=False.
            out_badfilm = root / "badfilm"
            (out_badfilm / "inputs").mkdir(parents=True)
            (out_badfilm / "inputs" / "film.json").write_text("{corrupt", encoding="utf-8")
            (out_badfilm / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out_badfilm), "film": script, "lang": "en",
            }), encoding="utf-8")
            rec_bf = {
                "id": "badfilm1", "kind": "film", "demo": False, "output_dir": str(out_badfilm),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-badfilm",
            }
            runner.records["badfilm1"] = rec_bf
            runner.save(rec_bf)
            r_bf = client.get("/api/jobs/badfilm1?include_logs=0", headers=headers)
            self.assertEqual(r_bf.status_code, 200, r_bf.get_data(as_text=True))
            self.assertTrue(r_bf.get_json()["state_unreadable"])
            self.assertFalse(r_bf.get_json()["can_resume_video"])

            # 2. Non-list redo=123 in request.json -> GET returns 200 with state_unreadable=True, and POST /pause & /stop never 500.
            out_redo = root / "badredo"
            (out_redo / "inputs").mkdir(parents=True)
            (out_redo / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_redo / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "pipeline", "reset_applied": True, "redo": 123,
                "frames": "shot", "output_dir": str(out_redo), "film": script, "lang": "en",
            }), encoding="utf-8")
            (out_redo / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": [1, "bad"]}), encoding="utf-8")
            rec_rd = {
                "id": "redo123", "kind": "film", "demo": False, "output_dir": str(out_redo),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-redo123",
            }
            runner.records["redo123"] = rec_rd
            runner.save(rec_rd)
            r_get = client.get("/api/jobs/redo123?include_logs=0", headers=headers)
            self.assertEqual(r_get.status_code, 200, r_get.get_data(as_text=True))
            self.assertTrue(r_get.get_json()["state_unreadable"])
            r_pause = client.post("/api/jobs/redo123/pause", json={"operation_id": "op-redo123"}, headers=headers)
            self.assertEqual(r_pause.status_code, 200, r_pause.get_data(as_text=True))
            r_stop = client.post("/api/jobs/redo123/stop", json={"operation_id": "op-redo123"}, headers=headers)
            self.assertIn(r_stop.status_code, (200, 202), r_stop.get_data(as_text=True))

    # Value: protects=real subprocess __main__ exit-75 boundary in h3ref.py and workbench.demo emitting JOB_PAUSED only to stderr; fails_when=JobPaused is uncaught (exit 1), exits 0 instead of 75, or leaks JOB_PAUSED JSON onto stdout; why_new=prior tests only called emit_paused_diagnostic in-process or spawned a synthetic sys.exit(75) script; seam=none; no_claim=remote provider network timeouts
    def test_worker_cli_entrypoints_exit_75_and_emit_job_paused_to_stderr_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. h3ref.py one with H3_DRAIN_ONLY=1 and no in-flight task -> exits 75 with JOB_PAUSED on stderr only.
            out_one = root / "cli-one"
            (out_one / "inputs").mkdir(parents=True)
            img = root / "ref.png"
            from PIL import Image
            Image.new("RGB", (64, 64), "#224466").save(img)
            prompt_file = out_one / "inputs" / "prompt.txt"
            prompt_file.write_text("calm studio desk", encoding="utf-8")
            env_one = {**os.environ, "H3_DRAIN_ONLY": "1", "RUNNINGHUB_API_KEY": "rh-test-dummy-0000"}
            proc_one = subprocess.run(
                [sys.executable, str(ROOT / "h3ref.py"), "one", "--prompt", str(prompt_file), "--image", str(img), "--out", str(out_one), "--seconds", "5"],
                capture_output=True, text=True, env=env_one, timeout=20,
            )
            self.assertEqual(proc_one.returncode, 75, (proc_one.stdout, proc_one.stderr))
            self.assertNotIn("JOB_PAUSED", proc_one.stdout)
            self.assertIn("JOB_PAUSED", proc_one.stderr)

            # 2. python -m workbench.demo with H3_WORKBENCH_WORKER=1 and pre-written control.json -> exits 75 with JOB_PAUSED on stderr only.
            out_demo = root / "cli-demo"
            (out_demo / "inputs").mkdir(parents=True)
            req_demo = out_demo / "inputs" / "request.json"
            req_demo.write_text(json.dumps({
                "kind": "one", "demo": True, "operation": "pipeline", "prompt": "calm desk",
                "seconds": 5, "aspect": "9:16", "output_dir": str(out_demo), "lang": "en",
            }), encoding="utf-8")
            _write_control(out_demo, "pause", "op-demo-75")
            env_demo = {
                **os.environ,
                "H3_WORKBENCH_WORKER": "1",
                "H3_WORKBENCH_OPERATION_ID": "op-demo-75",
            }
            proc_demo = subprocess.run(
                [sys.executable, "-m", "workbench.demo", str(req_demo)],
                cwd=str(ROOT), capture_output=True, text=True, env=env_demo, timeout=20,
            )
            self.assertEqual(proc_demo.returncode, 75, (proc_demo.stdout, proc_demo.stderr))
            self.assertNotIn("JOB_PAUSED", proc_demo.stdout)
            self.assertIn("JOB_PAUSED", proc_demo.stderr)


class ShipReviewPass2RegressionsTest(unittest.TestCase):
    """Red-first regression suite for Pass 2 specialist-batched and red-team findings."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=all segment/frame/assembly revision path joins and symlink checks across segments.py, storyboard.py, inputs.py, jobs.py, and h3ref/film.py; fails_when=crafted revision traversal or symlinked staged dir/state.json leaks external task data or mutates files outside out/inputs; why_new=Pass 1 only tested attempt_record without symlinks or downstream preview/continue/unsettled_tasks/storyboard/film._workbench_activity_locked; seam=none; no_claim=OS-level chroot isolation
    def test_revision_traversal_and_symlinks_blocked_across_all_consumers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            outside = root / "outside-victim"
            outside.mkdir()
            (outside / "state.json").write_text(
                json.dumps({"segs": {"0": {"zh": "LEAKED-PROMPT", "task": "leaked-task-999", "provider": "runninghub"}}}),
                encoding="utf-8",
            )
            outside_png = outside / "secret.png"
            outside_png.write_bytes(b"SECRET-PNG-BYTES")

            out = root / "job-sec-all"
            (out / "inputs" / "segment-rev1").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "secall1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-sa1",
            }
            runner.records["secall1"] = rec
            runner.save(rec)

            # 1. Traversal revision in segment-edit.json must not leak in preview_reconciled_segments or film._workbench_activity_locked.
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "rev1/../../../outside-victim", "applied": False}),
                encoding="utf-8",
            )
            recs, _, _ = segments.preview_reconciled_segments(out)
            self.assertNotIn("LEAKED-PROMPT", json.dumps(recs))
            self.assertNotIn("leaked-task-999", json.dumps(recs))
            self.assertEqual(film._workbench_activity_locked(out, skip_worker_lock=True), out / "inputs" / "segment-edit.json")
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": True, "revision": "rev1", "applied": False}),
                encoding="utf-8",
            )
            self.assertEqual(film._workbench_activity_locked(out, skip_worker_lock=True), out / "inputs" / "segment-edit.json")

            # 2. Symlinked staged state.json and symlinked staged dir must be rejected by attempt_record and unsettled_tasks (no leak in DELETE 400).
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "rev1", "applied": False}),
                encoding="utf-8",
            )
            os.symlink(outside / "state.json", out / "inputs" / "segment-rev1" / "state.json")
            ctx = segments.read_context({"output_dir": str(out)})
            self.assertEqual(segments.attempt_record(req, ctx, 1), ({}, {}))
            self.assertTrue(ctx.get("state_unreadable"))
            r_del = client.delete("/api/jobs/secall1", headers=headers)
            self.assertEqual(r_del.status_code, 400)
            self.assertNotIn("leaked-task-999", r_del.get_data(as_text=True))

            # Symlinked directory segment-revlink -> outside
            os.symlink(outside, out / "inputs" / "segment-revlink")
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revlink", "applied": False}),
                encoding="utf-8",
            )
            from workbench.jobs import unsettled_tasks
            items_u, unreadable_u = unsettled_tasks(out, "film")
            self.assertTrue(unreadable_u)
            self.assertNotIn("leaked-task-999", json.dumps(items_u))

            # 3. Traversal revision in frame-edit.json must be rejected by storyboard.regenerate without touching outside_png.
            (out / "inputs" / "frame-edit.json").write_text(
                json.dumps({"key": "s1-1", "prompt": "p", "revision": "../outside-victim/secret", "downloaded": True, "applied": False, "previous": {}, "cny": 0}),
                encoding="utf-8",
            )
            with self.assertRaises(Exception):
                storyboard.regenerate({**req, "operation": "frame"})
            self.assertTrue(outside_png.is_file())
            self.assertEqual(outside_png.read_bytes(), b"SECRET-PNG-BYTES")

    # Value: protects=inputs.validate, inputs.preflight, and Jobs._prepare_resume rejecting corrupt non-dict state.json/frames and state_unreadable jobs with HTTP 400 instead of 500; fails_when=corrupt state.json ([] or frames='corrupt' or frames['s1-1']=123) crashes POST /resume or POST /resume retrieve_only with HTTP 500; why_new=Pass 1 only tested GET /api/jobs/<id> on non-dict frame entries, never POST /resume or retrieve_only; seam=none; no_claim=repair of corrupted state.json
    def test_corrupt_state_json_rejects_resume_and_retrieve_only_with_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            out = root / "corrupt-resume"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            rec = {
                "id": "crres1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-cr1",
            }
            runner.records["crres1"] = rec
            runner.save(rec)

            for bad in ([], {"frames": "corrupt", "segs": {}}, {"frames": {"s1-1": 123}, "segs": {"0": {"task": "rh-123"}}}):
                (out / "state.json").write_text(json.dumps(bad), encoding="utf-8")
                r1 = client.post("/api/jobs/crres1/resume", json={}, headers=headers)
                self.assertEqual(r1.status_code, 400, (bad, r1.get_data(as_text=True)))
                self.assertEqual(r1.get_json()["code"], "resume")
                r2 = client.post("/api/jobs/crres1/resume", json={"intent": "retrieve_only"}, headers=headers)
                self.assertEqual(r2.status_code, 400, (bad, r2.get_data(as_text=True)))
                self.assertEqual(r2.get_json()["code"], "resume")

    # Value: protects=corrupt inputs/film.json rejecting POST /resume, /assemble, and /segments/<n>/regenerate with HTTP 400 rather than TypeError HTTP 500 when _snapshot returns review=None; fails_when=endpoints subscript snapshot['review'] before checking state_unreadable; why_new=Pass 1 only tested GET /api/jobs/<id> on truncated film.json; seam=none; no_claim=repairing corrupt film.json
    def test_corrupt_film_json_rejects_resume_and_video_ops_without_500(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            out = root / "badfilm-ops"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text("{corrupt", encoding="utf-8")
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "frames": "shot", "output_dir": str(out), "film": script, "lang": "en",
            }), encoding="utf-8")
            rec = {
                "id": "bfops1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-bfo1",
            }
            runner.records["bfops1"] = rec
            runner.save(rec)
            for path, body in (
                ("/api/jobs/bfops1/resume", {}),
                ("/api/jobs/bfops1/assemble", {"version": "v1"}),
                ("/api/jobs/bfops1/segments/1/regenerate", {"version": "v1"}),
            ):
                r = client.post(path, json=body, headers=headers)
                self.assertEqual(r.status_code, 400, (path, r.get_data(as_text=True)))

    # Value: protects=seg_edit_retrievable bypassing stale review.json, publishing staged file+cny without generated=True under drain_only with empty env, and excluding terminal_failed; fails_when=stale review returns 400 review_required, staged file+cny loops on JobPaused or fails preflight keys, or terminal_failed advertises retrieve_only; why_new=Pass 1 only tested matching confirmed_version and generated=True; seam=none; no_claim=live remote provider download
    def test_seg_edit_retrieve_only_bypasses_stale_review_and_publishes_staged_file_cny(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            out = root / "seg-stale-rev"
            staged_dir = out / "inputs" / "segment-revstale"
            staged_dir.mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            from PIL import Image
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#224466").save(out / "frames" / f"{key}.png")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "segment_revision": "revstale", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "frames": {
                    "s1-1": {"file": str(out / "frames" / "s1-1.png"), "prompt": "p1"},
                    "s1-2": {"file": str(out / "frames" / "s1-2.png"), "prompt": "p2"},
                },
                "segs": {},
            }), encoding="utf-8")
            # Intentionally stale confirmed_version so review.complete is False.
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": "stale-version", "dirty_segments": []}),
                encoding="utf-8",
            )
            cand = staged_dir / "clips" / "seg1.mp4"
            cand.parent.mkdir(parents=True)
            cand.write_bytes(b"MP4-BYTES")
            (staged_dir / "clips" / "seg1-last.jpg").write_bytes(b"JPG")
            # 1. Crash window: generated=False, publishing=False, staged has file+cny, no task.
            (staged_dir / "state.json").write_text(
                json.dumps({"segs": {"0": {"file": str(cand), "cny": 0.05}}}),
                encoding="utf-8",
            )
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revstale", "version": None, "generated": False, "publishing": False, "applied": False, "previous": {}}),
                encoding="utf-8",
            )
            rec = {
                "id": "segst1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-ss1",
            }
            runner.records["segst1"] = rec
            runner.save(rec)

            # Real unmocked preflight with EMPTY env must pass because candidate clip + cny are already staged!
            segments.preflight({**req, "drain_only": True}, {})
            snap = client.get("/api/jobs/segst1?include_logs=0", headers=headers).get_json()
            self.assertEqual(snap["recovery_action"], "retrieve_only")
            launched = []
            with mock.patch.object(runner, "launch", side_effect=lambda r, rq, e: launched.append(dict(rq))):
                r_res = client.post("/api/jobs/segst1/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(r_res.status_code, 200, r_res.get_data(as_text=True))
            self.assertEqual(len(launched), 1)
            self.assertTrue(launched[0].get("drain_only"))

            # Worker segments.regenerate with drain_only=True must publish (NOT raise JobPaused)!
            with mock.patch.object(media, "duration", return_value=4.0):
                segments.regenerate({**req, "drain_only": True})
            self.assertTrue((out / "clips" / "seg1.mp4").is_file())
            self.assertTrue(json.loads((out / "inputs" / "segment-edit.json").read_text(encoding="utf-8"))["applied"])

            # 2. Terminal failed staged record with file/cny must NOT advertise retrieve_only.
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revstale", "generated": False, "publishing": False, "applied": False, "previous": {}}),
                encoding="utf-8",
            )
            (staged_dir / "state.json").write_text(
                json.dumps({"segs": {"0": {"file": str(cand), "cny": 0.05, "terminal_failed": True, "error": "boom"}}}),
                encoding="utf-8",
            )
            rec["status"] = "stopped"
            runner.save(rec)
            snap_term = client.get("/api/jobs/segst1?include_logs=0", headers=headers).get_json()
            self.assertNotEqual(snap_term["recovery_action"], "retrieve_only")

    # Value: protects=state_unreadable enforcement across start_video_operation, edit_frame, continue_film, can_continue, kind=one bad_cny, and reset_applied=False corrupt redo; fails_when=mutating endpoints ignore state_unreadable and overwrite review.json or launch paid work; why_new=Pass 1 only checked _prepare_resume on reset_applied=True redo; seam=none; no_claim=live provider calls
    def test_mutating_endpoints_enforce_state_unreadable_and_kind_one_bad_cny(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)

            # 1. review.json with dirty_segments='corrupt' -> POST /assemble returns 400 and does NOT overwrite review.json.
            out1 = root / "bad-dirty"
            (out1 / "inputs").mkdir(parents=True)
            (out1 / "frames").mkdir(parents=True)
            from PIL import Image
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#224466").save(out1 / "frames" / f"{key}.png")
            (out1 / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req1 = {
                "kind": "film", "demo": True, "operation": "pipeline", "frames": "shot",
                "output_dir": str(out1), "film": script, "lang": "en",
            }
            (out1 / "inputs" / "request.json").write_text(json.dumps(req1), encoding="utf-8")
            (out1 / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            sb1 = storyboard.view(req1, runner.artifacts({"id": "bd1", "output_dir": str(out1)}, segments.read_context({"output_dir": str(out1)})), False, "bd1")
            ver1 = storyboard.review_status(req1, sb1)["version"]
            raw_rev = json.dumps({"confirmed_version": ver1, "dirty_segments": "corrupt"})
            (out1 / "inputs" / "review.json").write_text(raw_rev, encoding="utf-8")
            rec1 = {
                "id": "bd1", "kind": "film", "demo": True, "output_dir": str(out1),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-bd1",
            }
            runner.records["bd1"] = rec1
            runner.save(rec1)
            r_asm = client.post("/api/jobs/bd1/assemble", json={"version": "any"}, headers=headers)
            self.assertEqual(r_asm.status_code, 400, r_asm.get_data(as_text=True))
            self.assertEqual((out1 / "inputs" / "review.json").read_text(encoding="utf-8"), raw_rev)

            # 2. Truncated staged state.json -> POST /frames/s1-1 returns 400 (does not bypass segment_locked).
            (out1 / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": ver1, "dirty_segments": []}), encoding="utf-8")
            (out1 / "inputs" / "segment-revbad").mkdir(parents=True)
            (out1 / "inputs" / "segment-revbad" / "state.json").write_text("{broken", encoding="utf-8")
            (out1 / "inputs" / "segment-edit.json").write_text(json.dumps({"number": 1, "revision": "revbad", "applied": False}), encoding="utf-8")
            r_fr = client.post("/api/jobs/bd1/frames/s1-1", json={"prompt": "new prompt"}, headers=headers)
            self.assertEqual(r_fr.status_code, 400, r_fr.get_data(as_text=True))

            # 3. state.json with segs='corrupt' -> GET can_continue is False and POST /continue returns 400 (never 500).
            (out1 / "inputs" / "segment-edit.json").unlink()
            (out1 / "state.json").write_text(json.dumps({"frames": {}, "segs": "corrupt"}), encoding="utf-8")
            rec1["operation"] = "frames"
            req1["operation"] = "frames"
            (out1 / "inputs" / "request.json").write_text(json.dumps(req1), encoding="utf-8")
            runner.save(rec1)
            snap_c = client.get("/api/jobs/bd1?include_logs=0", headers=headers).get_json()
            self.assertFalse(snap_c["can_continue"])
            self.assertEqual(client.post("/api/jobs/bd1/continue", json={}, headers=headers).status_code, 400)

            # 4. kind='one' with cny='NaN' -> state_unreadable=True and can_resume_video=False.
            out_one = root / "one-nan"
            (out_one / "inputs").mkdir(parents=True)
            (out_one / "inputs" / "request.json").write_text(json.dumps({"kind": "one", "demo": False, "prompt": "p", "seconds": 5, "aspect": "9:16", "output_dir": str(out_one)}), encoding="utf-8")
            (out_one / "state.json").write_text(json.dumps({"task": "rh-1", "cny": "NaN"}), encoding="utf-8")
            rec_one = {
                "id": "onenan1", "kind": "one", "demo": False, "output_dir": str(out_one),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-on1",
            }
            runner.records["onenan1"] = rec_one
            runner.save(rec_one)
            snap_one = client.get("/api/jobs/onenan1?include_logs=0", headers=headers).get_json()
            self.assertTrue(snap_one["state_unreadable"])
            self.assertFalse(snap_one["can_resume_video"])

            # 5. Corrupt redo with reset_applied=False -> state_unreadable=True and POST /resume returns 400.
            (out1 / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            req1.update(operation="pipeline", reset_applied=False, redo=123)
            (out1 / "inputs" / "request.json").write_text(json.dumps(req1), encoding="utf-8")
            rec1.update(status="paused", operation="pipeline")
            runner.save(rec1)
            snap_r = client.get("/api/jobs/bd1?include_logs=0", headers=headers).get_json()
            self.assertTrue(snap_r["state_unreadable"])
            self.assertEqual(client.post("/api/jobs/bd1/resume", json={}, headers=headers).status_code, 400)

    # Value: protects=GET, POST /pause, and POST /stop surviving malformed nested segment/rewrite/files JSON without HTTP 500 AttributeError; fails_when=non-dict prompt_override/previous/files or absolute files key escapes _snapshot or _safe_control_snapshot/stop; why_new=Pass 1 only tested truncated text and non-list redo, never malformed nested segment dicts; seam=none; no_claim=auto-repair of corrupted files
    def test_pause_stop_and_get_survive_malformed_nested_segment_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)
            out = root / "nested-bad"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(
                json.dumps({"frames": {}, "segs": {"0": {"prompt_override": "corrupt", "unapplied_edit": "corrupt"}}}),
                encoding="utf-8",
            )
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "rev1", "previous": "corrupt", "files": {"/etc/passwd": "corrupt"}, "applied": False}),
                encoding="utf-8",
            )
            (out / "inputs" / "prompt-rewrite.json").write_text(
                json.dumps({"targets": ["corrupt"], "applied": False}),
                encoding="utf-8",
            )
            rec = {
                "id": "nest1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-nest1",
            }
            runner.records["nest1"] = rec
            runner.save(rec)
            r_get = client.get("/api/jobs/nest1?include_logs=0", headers=headers)
            self.assertEqual(r_get.status_code, 200, r_get.get_data(as_text=True))
            self.assertTrue(r_get.get_json()["state_unreadable"])
            r_pause = client.post("/api/jobs/nest1/pause", json={"operation_id": "op-nest1"}, headers=headers)
            self.assertEqual(r_pause.status_code, 200, r_pause.get_data(as_text=True))
            r_stop = client.post("/api/jobs/nest1/stop", json={"operation_id": "op-nest1"}, headers=headers)
            self.assertIn(r_stop.status_code, (200, 202), r_stop.get_data(as_text=True))

    # Value: protects=valid POST /api/jobs stripping all internal keys before real unmocked preflight and downloaded frame-edit retrieve_only needing no APIMART_API_KEY in real preflight; fails_when=_reconciled_segs/_restore_operation leak into preflight/request.json or downloaded frame-edit fails preflight without APIMART_API_KEY; why_new=Pass 1 mocked preflight in both tests; seam=none; no_claim=live network API calls
    def test_unmocked_preflight_strips_internal_keys_and_allows_downloaded_frame_retrieve(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=2)

            # 1. Valid POST /api/jobs (demo=True so real unmocked preflight runs) strips all internal keys from saved request.json.
            out_valid = root / "valid-strip"
            with mock.patch.object(runner, "launch"):
                r_ok = client.post("/api/jobs", json={
                    "kind": "film", "demo": True, "output_dir": str(out_valid),
                    "drain_only": True, "drain_no_assemble": True, "redo": [1],
                    "reset_applied": True, "resume_frame_tasks": True,
                    "_restore_operation": "frame", "_reconciled_segs": "bad", "_segment_preparation": {"bad": 1},
                    "film": script,
                }, headers=headers)
            self.assertEqual(r_ok.status_code, 201, r_ok.get_data(as_text=True))
            saved_req = json.loads((out_valid / "inputs" / "request.json").read_text(encoding="utf-8"))
            for key in ("drain_only", "drain_no_assemble", "redo", "reset_applied", "resume_frame_tasks",
                        "_restore_operation", "_reconciled_segs", "_segment_preparation"):
                self.assertNotIn(key, saved_req)
            runner.records[r_ok.get_json()["id"]]["status"] = "succeeded"
            runner.save(runner.records[r_ok.get_json()["id"]])

            # 2. Downloaded frame-edit retrieve_only with EMPTY env and REAL unmocked preflight succeeds (zero APIMART_API_KEY needed).
            out_fr = root / "fr-nokey"
            (out_fr / "inputs").mkdir(parents=True)
            (out_fr / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_fr / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "operation": "frame", "frames": "shot",
                "output_dir": str(out_fr), "film": script, "lang": "en",
            }), encoding="utf-8")
            (out_fr / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_fr / "inputs" / "frame-edit.json").write_text(
                json.dumps({"key": "s1-1", "prompt": "edited", "downloaded": True, "task": None, "applied": False}),
                encoding="utf-8",
            )
            rec_fr = {
                "id": "frnk1", "kind": "film", "demo": False, "output_dir": str(out_fr),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "frame", "operation_id": "op-frnk",
            }
            runner.records["frnk1"] = rec_fr
            runner.save(rec_fr)
            with mock.patch.object(runner, "launch"):
                r_fr = client.post("/api/jobs/frnk1/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(r_fr.status_code, 200, r_fr.get_data(as_text=True))
            runner.records["frnk1"]["status"] = "succeeded"
            runner.save(runner.records["frnk1"])

            # 3. edit_frame, continue_film, and start_video_operation all clear stale _restore_operation from request.json.
            from PIL import Image
            out_cl = root / "clear-restore"
            (out_cl / "inputs").mkdir(parents=True)
            (out_cl / "frames").mkdir(parents=True)
            (out_cl / "clips").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#224466").save(out_cl / "frames" / f"{key}.png")
            (out_cl / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_cl / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_cl / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            base_req = {
                "kind": "film", "demo": True, "operation": "frames", "frames": "shot",
                "output_dir": str(out_cl), "film": script, "lang": "en", "_restore_operation": "frame",
            }
            (out_cl / "inputs" / "request.json").write_text(json.dumps(base_req), encoding="utf-8")
            rec_cl = {
                "id": "clrst1", "kind": "film", "demo": True, "output_dir": str(out_cl),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-cl1",
            }
            runner.records["clrst1"] = rec_cl
            runner.save(rec_cl)
            with mock.patch.object(runner, "launch"):
                r_ef = client.post("/api/jobs/clrst1/frames/s1-1", json={"prompt": "fresh"}, headers=headers)
            self.assertEqual(r_ef.status_code, 200, r_ef.get_data(as_text=True))
            self.assertNotIn("_restore_operation", json.loads((out_cl / "inputs" / "request.json").read_text(encoding="utf-8")))

            # Reset to succeeded frames with stale _restore_operation -> continue_film clears it.
            (out_cl / "inputs" / "frame-edit.json").unlink(missing_ok=True)
            (out_cl / "inputs" / "request.json").write_text(json.dumps(base_req), encoding="utf-8")
            rec_cl.update(status="succeeded", operation="frames")
            runner.save(rec_cl)
            snap_cl = client.get("/api/jobs/clrst1?include_logs=0", headers=headers).get_json()
            with mock.patch.object(runner, "launch"):
                r_ct = client.post(
                    "/api/jobs/clrst1/continue",
                    json={"approved": True, "review_version": snap_cl["review"]["version"]},
                    headers=headers,
                )
            self.assertEqual(r_ct.status_code, 200, r_ct.get_data(as_text=True))
            self.assertNotIn("_restore_operation", json.loads((out_cl / "inputs" / "request.json").read_text(encoding="utf-8")))

            # Confirmed review + stale _restore_operation -> start_video_operation (rewrite_prompts) clears it.
            (out_cl / "inputs" / "request.json").write_text(
                json.dumps({**base_req, "operation": "pipeline", "_restore_operation": "frame"}),
                encoding="utf-8",
            )
            rec_cl.update(status="succeeded", operation="pipeline")
            runner.save(rec_cl)
            with mock.patch.object(runner, "launch"):
                r_vo = client.post("/api/jobs/clrst1/segments/rewrite", json={"scope": "missing"}, headers=headers)
            self.assertEqual(r_vo.status_code, 200, r_vo.get_data(as_text=True))
            self.assertNotIn("_restore_operation", json.loads((out_cl / "inputs" / "request.json").read_text(encoding="utf-8")))


class ShipReviewPass3AndStep11RegressionsTest(unittest.TestCase):
    """Red-first regression tests for Pass 3 + Step 11 multi-model adversarial & gate findings."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    @unittest.skipIf(os.name == "nt", "POSIX flock and FIFO semantics")
    def test_posix_worker_lock_blocks_succeeded_failed_and_fifo_does_not_hang(self):
        import fcntl
        from workbench import jobs as jobs_mod
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            out = root / "cli-locked-job"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "clilk1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-cl1",
            }
            runner.records["clilk1"] = rec
            runner.save(rec)
            lock_path = out / "inputs" / "worker.lock"
            with lock_path.open("a+b") as h:
                fcntl.flock(h.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    for st in ("succeeded", "failed"):
                        rec["status"] = st
                        runner.save(rec)
                        self.assertTrue(runner._record_owns_live_process(rec, mutate_stale=False)[0], st)
                        with self.assertRaises(InputError):
                            runner.available()
                        r_del = client.delete("/api/jobs/clilk1", headers=headers)
                        self.assertEqual(r_del.status_code, 400, (st, r_del.get_data(as_text=True)))
                        self.assertEqual(r_del.get_json()["code"], "job_delete_active")
                        self.assertTrue(runner.has_active_work(), st)
                        self.assertTrue(runner.has_active_video_work(), st)
                finally:
                    fcntl.flock(h.fileno(), fcntl.LOCK_UN)

            # FIFO at worker.lock must fail closed immediately without hanging!
            fifo_dir = root / "fifo-job"
            (fifo_dir / "inputs").mkdir(parents=True)
            os.mkfifo(fifo_dir / "inputs" / "worker.lock")
            t0 = time.monotonic()
            self.assertTrue(jobs_mod.worker_locked(str(fifo_dir)))
            # gstack-timing-ok: verifies O_NONBLOCK FIFO check does not block indefinitely
            self.assertLess(time.monotonic() - t0, 2.0)

    def test_staged_clip_ready_blocks_all_mutation_guards_and_cli_lock(self):
        from PIL import Image
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            out = root / "staged-lock"
            staged_dir = out / "inputs" / "segment-revpaid1"
            (staged_dir / "clips").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            for s_obj in film.plan(script["shots"]):
                for p_obj in film.refs(script, s_obj, "shot"):
                    if p_obj["kind"] == "frame":
                        Image.new("RGB", (64, 64), "#224466").save(out / "frames" / f"s{s_obj['idx'] + 1}-{p_obj['shot'] + 1}.png")
            (out / "clips" / "seg1.mp4").write_bytes(b"OLD1")
            (out / "clips" / "seg2.mp4").write_bytes(b"OLD2")
            cand = staged_dir / "clips" / "seg1.mp4"
            cand.write_bytes(b"NEW-PAID-1")
            (staged_dir / "clips" / "seg1-last.jpg").write_bytes(b"JPG")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (staged_dir / "state.json").write_text(
                json.dumps({"segs": {"0": {"file": str(cand), "cny": 0.42}}}),
                encoding="utf-8",
            )
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({
                    "number": 1, "revision": "revpaid1", "version": segments.clip_version(out / "clips" / "seg1.mp4", out),
                    "generated": False, "publishing": False, "applied": False, "previous": {},
                }),
                encoding="utf-8",
            )
            rec = {
                "id": "stglk1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-sl1",
            }
            runner.records["stglk1"] = rec
            runner.save(rec)

            ctx = segments.read_context(req)
            cards = segments.view(req, [], True, context=ctx)
            self.assertTrue(cards[0]["publishing"])
            self.assertFalse(cards[0]["can_regenerate"])
            self.assertFalse(cards[0]["can_rewrite"])

            v1 = segments.clip_version(out / "clips" / "seg1.mp4", out)
            v2 = segments.clip_version(out / "clips" / "seg2.mp4", out)
            with self.assertRaises(InputError):
                segments.regeneration_plan(req, 1, v1, prompt="overwrite", prompt_format="source", prompt_version=cards[0]["prompt_version"])
            with self.assertRaises(InputError):
                segments.regeneration_plan(req, 2, v2, prompt="other", prompt_format="source", prompt_version=cards[1]["prompt_version"])
            with self.assertRaises(InputError):
                segments.require_committed_publication(req)
            with self.assertRaises(InputError):
                segments.prepare_rewrite_segment(req, 1, prompt="rw", prompt_format="source", prompt_version=cards[0]["prompt_version"])
            with self.assertRaises(InputError):
                segments.prepare_rewrite_prompts(req, scope="all")
            self.assertIsNotNone(film._workbench_activity_locked(out, skip_worker_lock=True))

            # edit_frame and continue_film must also reject while paid staged clip is unpublished.
            r_ef = client.post("/api/jobs/stglk1/frames/s1-1", json={"prompt": "edited"}, headers=headers)
            self.assertEqual(r_ef.status_code, 400, r_ef.get_data(as_text=True))
            snap = client.get("/api/jobs/stglk1?include_logs=0", headers=headers).get_json()
            r_ct = client.post(
                "/api/jobs/stglk1/continue",
                json={"approved": True, "review_version": snap["review"]["version"]},
                headers=headers,
            )
            self.assertEqual(r_ct.status_code, 400, r_ct.get_data(as_text=True))

    def test_offline_settlement_empty_dir_eacces_and_downgrade_fail_closed(self):
        from scripts.prepare_downgrade import prepare_downgrade
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Active non-demo job with missing output_dir recovered on Jobs.__init__ -> state_unreadable=True & DELETE blocked!
            store = root / ".wb-off"
            (store / "jobs").mkdir(parents=True)
            missing_dir = root / "unmounted-drive"
            (store / "jobs" / "off1.json").write_text(json.dumps({
                "id": "off1", "kind": "film", "demo": False, "output_dir": str(missing_dir),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-off1",
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
                from workbench.server import create_app
                app = create_app(store, root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            runner = app.extensions["jobs"]
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            self.assertTrue(runner.records["off1"].get("state_unreadable"))
            r_del_off = client.delete("/api/jobs/off1", headers=headers)
            self.assertEqual(r_del_off.status_code, 400, r_del_off.get_data(as_text=True))

            # 2. Empty mountpoint directory (out_dir exists, state.json absent) with persisted has_unsettled_tasks=True blocks DELETE.
            empty_dir = root / "empty-mount"
            empty_dir.mkdir()
            rec_em = {
                "id": "empty1", "kind": "film", "demo": False, "output_dir": str(empty_dir),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-em1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            runner.records["empty1"] = rec_em
            runner.save(rec_em)
            r_del_em = client.delete("/api/jobs/empty1", headers=headers)
            self.assertEqual(r_del_em.status_code, 400, r_del_em.get_data(as_text=True))

            # 3. Broken symlink and EACCES (POSIX non-root) fail closed in _safe_read_json_dict & storyboard.read_json_safe.
            brk = root / "broken-state.json"
            os.symlink(root / "does-not-exist.json", brk)
            self.assertEqual(jobs_mod._safe_read_json_dict(brk), (None, True))
            self.assertEqual(storyboard.read_json_safe(brk, {}), ({}, True))
            if os.name != "nt" and os.geteuid() != 0:
                locked_dir = root / "eacces-job"
                (locked_dir / "inputs").mkdir(parents=True)
                (locked_dir / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "task": "t1"}), encoding="utf-8")
                os.chmod(locked_dir / "inputs", 0o000)
                try:
                    self.assertEqual(jobs_mod._safe_read_json_dict(locked_dir / "inputs" / "frame-edit.json"), (None, True))
                    _, unreadable = jobs_mod.unsettled_tasks(locked_dir, "film")
                    self.assertTrue(unreadable)
                finally:
                    os.chmod(locked_dir / "inputs", 0o700)

            # 4. prepare_downgrade blocks offline interrupted film missing flags AND offline succeeded film with has_unsettled_tasks=True.
            dg_store = root / ".wb-dg"
            (dg_store / "jobs").mkdir(parents=True)
            (dg_store / "jobs" / "dg1.json").write_text(json.dumps({
                "id": "dg1", "kind": "film", "demo": False, "status": "interrupted",
                "output_dir": str(root / "missing-dg1"),
            }), encoding="utf-8")
            (dg_store / "jobs" / "dg2.json").write_text(json.dumps({
                "id": "dg2", "kind": "film", "demo": False, "status": "succeeded",
                "output_dir": str(root / "missing-dg2"), "has_unsettled_tasks": True, "state_unreadable": False,
            }), encoding="utf-8")
            cnt, _, blockers = prepare_downgrade(dg_store, dry_run=True)
            self.assertEqual(cnt, 0)
            joined = "\n".join(blockers)
            self.assertIn("dg1", joined)
            self.assertIn("dg2", joined)

    def test_windows_ntfs_junction_blocked_in_control_and_open_folder(self):
        from h3ref import control
        from workbench import server as server_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            out = root / "junc-job"
            (out / "inputs").mkdir(parents=True)
            ctrl = out / "inputs" / "control.json"
            ctrl.write_text(json.dumps({"action": "pause"}), encoding="utf-8")
            rec = {
                "id": "junc1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-j1",
            }
            runner.records["junc1"] = rec
            runner.save(rec)

            # Junction on inputs blocks safe_inputs_child, safe_staged_state_path, write_control_file, and unlink_control_file.
            with mock.patch.object(Path, "is_junction", lambda p: p.name == "inputs", create=True):
                self.assertIsNone(control.safe_inputs_child(out, "segment-r1"))
                self.assertIsNone(control.safe_staged_state_path(out, "r1"))
                with self.assertRaises(OSError):
                    control.write_control_file(out, {"action": "pause"})
                control.unlink_control_file(out)
            self.assertTrue(ctrl.exists())

            # Junction on output_dir blocks POST /open-folder BEFORE exists().
            with mock.patch.object(server_mod, "_is_windows", return_value=True), \
                 mock.patch.object(Path, "is_junction", return_value=True, create=True), \
                 mock.patch.object(Path, "exists", side_effect=AssertionError("must reject junction before exists()")):
                r_of = client.post("/api/jobs/junc1/open-folder", headers=headers)
            self.assertEqual(r_of.status_code, 400, r_of.get_data(as_text=True))
            self.assertEqual(r_of.get_json()["code"], "open_folder_unsafe_target")

    def test_planned_totals_survives_lowered_max_segments_and_comfy_drain_probes_saved_url(self):
        from h3ref import colab_runtime, comfy
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            script = _sample_film(root, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "shot",
                "output_dir": str(root / "maxseg"), "film": script, "lang": "en",
            }
            with mock.patch.dict(os.environ, {"H3_MAX_SEGMENTS": "1"}):
                self.assertEqual(jobs_mod._planned_totals(req), (0, 0))

            # ComfyUI drain_only: seg 0 has saved URL (online), seg 1 has no saved URL (needs_pool_url=True, pool offline).
            out_c = root / "comfy-mix"
            (out_c / "inputs").mkdir(parents=True)
            (out_c / "frames").mkdir(parents=True)
            (out_c / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req_c = {**req, "output_dir": str(out_c)}
            (out_c / "inputs" / "request.json").write_text(json.dumps(req_c), encoding="utf-8")
            (out_c / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {
                        "task": "c-t1",
                        "provider": "comfyui",
                        "comfyui_url": "https://saved-online.example",
                        "comfyui_key_fp": comfy.key_fingerprint("demo-aaaaaaaaaaaa"),
                    },
                    "1": {"task": "c-t2", "provider": "comfyui"},
                },
            }), encoding="utf-8")
            rec_c = {
                "id": "cmix1", "kind": "film", "demo": False, "output_dir": str(out_c),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-cm1",
            }
            runner.records["cmix1"] = rec_c
            runner.save(rec_c)
            probed = []

            def fake_probe(env_arg):
                url_str = env_arg.get("COMFYUI_URL", "")
                probed.append(url_str)
                return {"online": "https://saved-online.example" in url_str}

            runner.env_provider = lambda: {
                "VIDEO_PROVIDER": "comfyui",
                "COMFYUI_URL": "https://pool-offline.example",
                "COMFYUI_API_KEY": "demo-aaaaaaaaaaaa",
            }
            with mock.patch.object(colab_runtime, "probe_comfyui", side_effect=fake_probe), \
                 mock.patch.object(runner, "launch"):
                r_ret = client.post("/api/jobs/cmix1/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(r_ret.status_code, 200, (probed, r_ret.get_data(as_text=True)))
            self.assertTrue(any("https://saved-online.example" in u and "https://pool-offline.example" in u for u in probed), probed)

    def test_stop_rejects_huge_wait_seconds_and_exposes_submission_unknown(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            out = root / "stop-subunk"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "prompt": "p", "seconds": 5, "aspect": "16:9",
                "output_dir": str(out), "lang": "en",
            }), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"submission_unknown": True, "provider": "runninghub"}), encoding="utf-8")
            rec = {
                "id": "stpu1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-su1",
            }
            runner.records["stpu1"] = rec
            runner.save(rec)
            # Huge integer wait_seconds must return 400, not 500 OverflowError.
            r_big = client.post("/api/jobs/stpu1/stop", data='{"wait_seconds": ' + ("9" * 400) + '}', content_type="application/json", headers=headers)
            self.assertEqual(r_big.status_code, 400, r_big.get_data(as_text=True))

            # Snapshot & RunOutcome expose has_submission_unknown=True when submission_unknown is present.
            snap = client.get("/api/jobs/stpu1?include_logs=0", headers=headers).get_json()
            self.assertTrue(snap.get("has_submission_unknown"))
            self.assertTrue(snap.get("has_unsettled_tasks"))
            outcome = jobs_mod.RunOutcome("stpu1", "stopped", "op-su1", has_unsettled_tasks=True, has_submission_unknown=True)
            self.assertTrue(outcome.to_payload()["has_submission_unknown"])
            self.assertTrue(outcome.to_payload()["has_unsettled_tasks"])

    def test_high_value_low_risk_fixes_logs_reset_drain_prompt_colab_prefill_and_validate(self):
        from h3ref import colab_runtime, rewrite
        from workbench import inputs as inputs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            out = root / "lowrisk-job"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "lrisk1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-lr1",
            }
            runner.records["lrisk1"] = rec
            runner.save(rec)

            # 1. read_log_chunk returns reset=True when log truncated to 0 or missing while caller has offset > 0.
            log_path = runner.storage / "jobs" / "lrisk1.log"
            log_path.write_text("", encoding="utf-8")
            chunk_empty = runner.read_log_chunk("lrisk1", offset=42, generation="1:abcd")
            self.assertTrue(chunk_empty["reset"])
            log_path.unlink()
            chunk_missing = runner.read_log_chunk("lrisk1", offset=42, generation="1:abcd")
            self.assertTrue(chunk_missing["reset"])

            # 2. segments.prepare_prompt skips paid rewrite when drain_only=True and staged task exists without h3.
            script = _sample_film(root, shots=2)
            seg_out = root / "drain-prompt"
            staged_job = film.Job(seg_out / "inputs" / "segment-revdp")
            staged_job.put("segs", "0", task="accepted-task-1", provider="runninghub")
            seg_req = {
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "frames": "shot", "output_dir": str(seg_out), "film": script, "lang": "en", "drain_only": True,
            }
            pending = {
                "number": 1, "revision": "revdp", "prompt": "new zh", "prompt_format": "source",
                "previous": {}, "source_version": "sv1", "reference_version": "rv1",
            }
            with mock.patch.object(rewrite, "rewrite", side_effect=AssertionError("must not call LLM rewrite during drain_only")):
                segments.prepare_prompt(staged_job, seg_req, pending, film.plan(script["shots"])[0])

            # 3. ColabRuntimeManager preserves H3_COLAB_MAX_LOGS=500 across subsequent environ=None logs & _BoundedTextCollector is thread-safe.
            mgr = colab_runtime.ColabRuntimeManager(root / ".colab-st")
            for i in range(300):
                mgr._append_log(f"line-{i}", slot="primary", environ={"H3_COLAB_MAX_LOGS": "500"})
            mgr._append_log("status-line-no-env", slot="primary")
            self.assertEqual(len(mgr._slot("primary").logs), 301)

            collector = colab_runtime._BoundedTextCollector(max_bytes=2048)
            errors = []
            stop_ev = threading.Event()

            def writer():
                for i in range(400):
                    collector.append(f"chunk-{i}-" + ("x" * 64) + "\n")
                stop_ev.set()

            def reader():
                while not stop_ev.is_set():
                    try:
                        _ = collector.text()
                    except Exception as exc:
                        errors.append(exc)

            tw = threading.Thread(target=writer)
            tr = threading.Thread(target=reader)
            tw.start(); tr.start()
            tw.join(5); tr.join(5)
            self.assertEqual(errors, [])

            # 4. GET /api/jobs/<id>/prefill rejects symlinked inputs/request.json with 400 job_prefill_corrupt.
            secret_req = root / "outside-req.json"
            secret_req.write_text(json.dumps({"kind": "one", "prompt": "SECRET"}), encoding="utf-8")
            os.symlink(secret_req, out / "inputs" / "request.json")
            r_pf = client.get("/api/jobs/lrisk1/prefill", headers=headers)
            self.assertEqual(r_pf.status_code, 400, r_pf.get_data(as_text=True))
            self.assertEqual(r_pf.get_json()["code"], "job_prefill_corrupt")

            # 5. inputs.validate with drain_only=True accepts corrupt existing reference image, while normal validate rejects it.
            bad_img = root / "corrupt-ref.png"
            bad_img.write_bytes(b"NOT-A-VALID-PNG")
            payload = {
                "kind": "one", "demo": False, "prompt": "a wave", "seconds": 5,
                "aspect": "16:9", "images": [str(bad_img)],
            }
            validated = inputs_mod.validate({**payload, "drain_only": True}, root)
            self.assertEqual(validated["images"], [str(bad_img.resolve())])
            from workbench.i18n import InputError
            with self.assertRaises(InputError):
                inputs_mod.validate(payload, root)


class ShipStep7CoverageGapsTest(unittest.TestCase):
    """Targeted coverage for untested changed branches identified by Step 7 audit."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=workbench/jobs.py _bg_stop bounded submission_unknown grace window before stop_child; fails_when=stop() kills child before in-flight submit persists its task_id or hangs indefinitely when submission_unknown never clears; why_new=no existing stop() test exercises _bg_stop with submission_unknown on disk; seam=none; no_claim=real OS SIGTERM timing beyond mocked stop_child
    def test_bg_stop_submission_unknown_grace_waits_for_task_id_and_bounds_stuck_submit(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            # 1. When submission_unknown is on disk, _bg_stop waits until task_id lands before calling stop_child().
            out1 = root / "grace-clear"
            (out1 / "inputs").mkdir(parents=True)
            state1 = out1 / "state.json"
            state1.write_text(json.dumps({"submission_unknown": True, "provider": "runninghub"}), encoding="utf-8")
            rec1 = {
                "id": "grc1", "kind": "one", "demo": False, "output_dir": str(out1),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-grc1", "pid": 31337,
            }
            runner.records["grc1"] = rec1
            runner.save(rec1)
            rs1 = jobs_mod.RunState("op-grc1")
            runner._run_states["grc1"] = rs1
            child1 = mock.Mock(pid=31337)
            child1.poll.return_value = None
            runner.children["grc1"] = child1

            events = []
            real_unsettled = jobs_mod.unsettled_tasks
            polls = {"n": 0}

            def _clearing_unsettled(job_dir, kind):
                polls["n"] += 1
                items, unreadable = real_unsettled(job_dir, kind)
                if polls["n"] == 1:
                    events.append("saw_submission_unknown")
                    # Simulate worker persisting accepted task_id during the grace window.
                    state1.write_text(
                        json.dumps({"task": "rh-accepted-99", "submission_unknown": False, "provider": "runninghub"}),
                        encoding="utf-8",
                    )
                return items, unreadable

            def _stop_child_1(_ch):
                events.append("stop_child_called")
                saved = json.loads(state1.read_text(encoding="utf-8"))
                self.assertEqual(saved.get("task"), "rh-accepted-99")
                self.assertFalse(saved.get("submission_unknown"))
                with runner.lock:
                    rec1.update(status="stopped", error=None)
                    runner.children.pop("grc1", None)
                    rs1.outcome = jobs_mod.RunOutcome("grc1", "stopped", "op-grc1")
                    rs1.event.set()

            with mock.patch.object(jobs_mod, "unsettled_tasks", side_effect=_clearing_unsettled), \
                 mock.patch.object(jobs_mod, "stop_child", side_effect=_stop_child_1):
                code1, payload1 = runner.stop("grc1", operation_id="op-grc1", wait_seconds=3.0)
            self.assertEqual(code1, 200)
            self.assertEqual(payload1["status"], "stopped")
            self.assertEqual(events, ["saw_submission_unknown", "stop_child_called"])
            self.assertGreaterEqual(polls["n"], 2)

            # 2. When submission_unknown never clears, _bg_stop still calls stop_child() once the 0.5s cap elapses.
            out2 = root / "grace-stuck"
            (out2 / "inputs").mkdir(parents=True)
            (out2 / "state.json").write_text(
                json.dumps({"submission_unknown": True, "provider": "runninghub"}), encoding="utf-8"
            )
            rec2 = {
                "id": "grc2", "kind": "one", "demo": False, "output_dir": str(out2),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-grc2", "pid": 31338,
            }
            runner.records["grc2"] = rec2
            runner.save(rec2)
            rs2 = jobs_mod.RunState("op-grc2")
            runner._run_states["grc2"] = rs2
            child2 = mock.Mock(pid=31338)
            child2.poll.return_value = None
            runner.children["grc2"] = child2
            stopped2 = threading.Event()

            def _stop_child_2(_ch):
                stopped2.set()
                with runner.lock:
                    rec2.update(status="stopped", error=None)
                    runner.children.pop("grc2", None)
                    rs2.outcome = jobs_mod.RunOutcome("grc2", "stopped", "op-grc2", has_unsettled_tasks=True, has_submission_unknown=True)
                    rs2.event.set()

            with mock.patch.object(jobs_mod, "SUBMISSION_STOP_GRACE_ASYNC_SECONDS", 0.15), \
                 mock.patch.object(jobs_mod, "stop_child", side_effect=_stop_child_2):
                code2, payload2 = runner.stop("grc2", operation_id="op-grc2", wait_seconds=3.0)
            self.assertEqual(code2, 200)
            self.assertEqual(payload2["status"], "stopped")
            self.assertTrue(stopped2.is_set())
            self.assertIn("[WARN] submission_unknown remained after", (runner.storage / "jobs" / "grc2.log").read_text(encoding="utf-8"))

    # Value: protects=workbench/jobs.py summaries() active-job _active_stamp cache reuse and disk-mutation invalidation (state.json and staged segment state); fails_when=repeated active polls recompute disk summaries redundantly or fail to invalidate when state.json or staged segment-<rev>/state.json mutates; why_new=existing summary cache tests only cover settled records and never exercise the active _active_stamp branch; seam=none; no_claim=filesystem mtime granularity finer than OS resolution (writes change file size)
    def test_summaries_active_stamp_cache_hits_and_invalidates_on_disk_mutations(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "active-film"
            script = _sample_film(root, shots=2)
            with mock.patch.object(jobs_mod, "preflight"), mock.patch.object(runner, "launch"):
                created = runner.create(
                    {"kind": "film", "demo": False, "output_dir": str(out), "frames": "shot", "film": script},
                    {},
                    "en",
                )
            jid = created["id"]
            (out / "frames").mkdir(exist_ok=True)
            (out / "clips").mkdir(exist_ok=True)
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = runner.records[jid]
            rec["status"] = "running"
            rec["operation"] = "pipeline"
            runner.save(rec)
            runner.invalidate_summary_cache(jid)

            with mock.patch.object(runner, "_compute_disk_summary", wraps=runner._compute_disk_summary) as spy:
                # 1. Two consecutive polls with identical disk state hit _active_stamp cache (1 compute total).
                first = runner.summaries()
                second = runner.summaries()
                self.assertEqual(spy.call_count, 1)
                self.assertEqual(first[0]["cost_cny"], 0.0)
                self.assertFalse(first[0]["has_unsettled_tasks"])
                self.assertEqual(second[0]["cost_cny"], 0.0)

                # 2. Mutating state.json & adding a frame changes _active_stamp -> recomputes & reflects new cost/unsettled.
                (out / "frames" / "s1-1.png").write_bytes(b"PNGDATA")
                (out / "state.json").write_text(json.dumps({
                    "frames": {"s1-1": {"file": str(out / "frames" / "s1-1.png"), "cny": 0.17}},
                    "segs": {"0": {"task": "rh-live-1", "provider": "runninghub"}},
                }), encoding="utf-8")
                third = runner.summaries()
                self.assertEqual(spy.call_count, 2)
                self.assertEqual(third[0]["progress"]["frames"], 1)
                self.assertEqual(third[0]["cost_cny"], 0.17)
                self.assertTrue(third[0]["has_unsettled_tasks"])

                # 3. Mutating staged inputs/segment-<rev>/state.json invalidates _active_stamp cache.
                (out / "state.json").write_text(json.dumps({
                    "frames": {"s1-1": {"file": str(out / "frames" / "s1-1.png"), "cny": 0.17}},
                    "segs": {},
                }), encoding="utf-8")
                staged_dir = out / "inputs" / "segment-revact1"
                staged_dir.mkdir(parents=True)
                (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                    "number": 1, "revision": "revact1", "applied": False, "previous": {},
                }), encoding="utf-8")
                (staged_dir / "state.json").write_text(json.dumps({"segs": {}}), encoding="utf-8")
                fourth = runner.summaries()
                self.assertEqual(spy.call_count, 3)
                self.assertFalse(fourth[0]["has_unsettled_tasks"])

                (staged_dir / "state.json").write_text(
                    json.dumps({"segs": {"0": {"task": "staged-t1", "provider": "runninghub", "submitted": 1.0}}}),
                    encoding="utf-8",
                )
                fifth = runner.summaries()
                self.assertEqual(spy.call_count, 4)
                self.assertTrue(fifth[0]["has_unsettled_tasks"])

    # Value: protects=workbench/references.py project_prefill kind=one path stripping/seed sanitization, workbench/server.py job_prefill size-cap & FIFO non-regular guards, and job_logs upper limit (262144) validation; fails_when=kind=one prefill leaks local image paths or accepts bool seed, oversized/FIFO request.json OOMs or blocks Flask, or /logs accepts limit > 262144; why_new=existing prefill HTTP tests only cover kind=film and symlink/corrupt JSON, and /logs tests only check limit=1 lower bound; seam=none; no_claim=Windows named pipes (FIFO subtest POSIX-only)
    def test_prefill_one_path_stripping_fifo_oversized_and_logs_upper_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]
            out = root / "one-prefill"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "pfone1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-pf1",
            }
            runner.records["pfone1"] = rec
            runner.save(rec)

            # 1. kind="one" prefill strips local image paths, unknown keys, and rejects boolean seed while preserving int seed.
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "prompt": "Ocean waves at dusk",
                "seconds": 8, "aspect": "16:9", "seed": True, "check": True,
                "images": ["/Users/alice/private/a.png", "/Users/alice/private/b.png"],
                "output_dir": "/Users/alice/secret-dir", "internal_secret": "leak",
            }), encoding="utf-8")
            r1 = client.get("/api/jobs/pfone1/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(r1.status_code, 200, r1.get_data(as_text=True))
            body1 = r1.get_json()
            self.assertEqual(body1["kind"], "one")
            self.assertEqual(body1["prompt"], "Ocean waves at dusk")
            self.assertEqual(body1["seconds"], 8)
            self.assertEqual(body1["aspect"], "16:9")
            self.assertIsNone(body1["seed"])
            self.assertTrue(body1["check"])
            self.assertEqual(body1["images"], [])
            self.assertTrue(body1["references_omitted"])
            self.assertEqual(body1["omitted_reference_count"], 2)
            self.assertNotIn("output_dir", body1)
            self.assertNotIn("internal_secret", body1)
            self.assertNotIn("/Users/alice", r1.get_data(as_text=True))

            # Integer seed is preserved.
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "prompt": "Keep seed", "seconds": 5,
                "aspect": "9:16", "seed": 424242, "images": [],
            }), encoding="utf-8")
            r2 = client.get("/api/jobs/pfone1/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.get_json()["seed"], 424242)
            self.assertFalse(r2.get_json()["references_omitted"])

            # 2. Oversized (>10 MiB) request.json returns 400 RFC 9457 job_prefill_corrupt without reading it into memory.
            req_file = out / "inputs" / "request.json"
            with req_file.open("wb") as fh:
                fh.truncate(10 * 1024 * 1024 + 1)
            r_big = client.get("/api/jobs/pfone1/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(r_big.status_code, 400)
            self.assertEqual(r_big.mimetype, "application/problem+json")
            self.assertEqual(r_big.get_json()["code"], "job_prefill_corrupt")

            # 3. Non-regular FIFO at inputs/request.json returns 400 job_prefill_corrupt immediately without blocking.
            if os.name != "nt":
                req_file.unlink()
                os.mkfifo(req_file)
                t0 = time.monotonic()
                r_fifo = client.get("/api/jobs/pfone1/prefill", headers={"Accept-Language": "en"})
                # gstack-timing-ok: verifies O_NONBLOCK FIFO guard returns immediately
                self.assertLess(time.monotonic() - t0, 2.0)
                self.assertEqual(r_fifo.status_code, 400)
                self.assertEqual(r_fifo.mimetype, "application/problem+json")
                self.assertEqual(r_fifo.get_json()["code"], "job_prefill_corrupt")

            # 4. GET /api/jobs/<id>/logs rejects limit > 262144 and non-numeric limit with RFC 9457 400.
            for query in ("limit=262145", "limit=abc", "offset=" + ("9" * 19)):
                r_lim = client.get(f"/api/jobs/pfone1/logs?{query}", headers={"Accept-Language": "en"})
                self.assertEqual(r_lim.status_code, 400, query)
                self.assertEqual(r_lim.mimetype, "application/problem+json")
                self.assertEqual(r_lim.get_json()["code"], "invalid_log_offset")


class ShipReviewPass1SecurityAndCrashRegressionsTest(unittest.TestCase):
    """Regressions for Step 9 Pass 1 specialist + red-team security and crash findings."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=h3ref/control.py is_reparse_or_symlink Python 3.10-3.11 Windows NTFS junction fallback via os.lstat; fails_when=Path.is_junction is absent on Python 3.10-3.11 and NTFS junctions bypass control/open-folder guards; why_new=existing test_windows_ntfs_junction_blocked_in_control_and_open_folder mocks Path.is_junction with create=True and never exercises lstat fallback; seam=none; no_claim=real Win32 kernel NTFS reparse attributes
    def test_is_reparse_or_symlink_detects_ntfs_junction_without_path_is_junction(self):
        from types import SimpleNamespace
        from h3ref import control

        mount_st = SimpleNamespace(st_file_attributes=0x400, st_reparse_tag=0xA0000003)
        symlink_st = SimpleNamespace(st_file_attributes=0x400, st_reparse_tag=0xA000000C)
        regular_st = SimpleNamespace(st_file_attributes=0x10, st_reparse_tag=0)
        with mock.patch.object(Path, "is_symlink", return_value=False), \
             mock.patch.object(Path, "is_junction", None, create=True):
            with mock.patch("h3ref.control.os.lstat", return_value=mount_st):
                self.assertTrue(control.is_reparse_or_symlink(Path("C:/tmp/junc")))
            with mock.patch("h3ref.control.os.lstat", return_value=symlink_st):
                self.assertTrue(control.is_reparse_or_symlink(Path("C:/tmp/sym")))
            with mock.patch("h3ref.control.os.lstat", return_value=regular_st):
                self.assertFalse(control.is_reparse_or_symlink(Path("C:/tmp/plain")))
            with mock.patch("h3ref.control.os.lstat", side_effect=FileNotFoundError):
                self.assertFalse(control.is_reparse_or_symlink(Path("C:/tmp/missing")))

    # Value: protects=h3ref/film.py _posix_worker_lock_path/hold_posix_worker_lock and workbench/jobs.py worker_locked/Jobs.run against symlinked inputs/worker.lock and FIFOs; fails_when=dangling symlink creates external file, symlinked inputs bypasses worker_locked, or FIFO blocks lock probe; why_new=no existing test covers film.py worker.lock symlink/FIFO safety or symlinked inputs dir in worker_locked/Jobs.run; seam=none; no_claim=Windows locking semantics (POSIX-only)
    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_posix_worker_lock_blocks_symlinks_parent_symlinks_and_fifos(self):
        from h3ref import film
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Dangling symlink at inputs/worker.lock must NOT create external victim file.
            job1 = root / "job1"
            (job1 / "inputs").mkdir(parents=True)
            victim = root / "external_victim.lock"
            os.symlink(victim, job1 / "inputs" / "worker.lock")
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}, clear=False):
                self.assertEqual(film._posix_worker_lock_path(job1), job1 / "inputs" / "worker.lock")
                with self.assertRaises(RuntimeError):
                    with film.hold_posix_worker_lock(job1):
                        pass
            self.assertFalse(victim.exists())

            # 2. Symlinked inputs/ directory must fail closed in worker_locked(), hold_posix_worker_lock(), and Jobs.run().
            ext_dir = root / "ext_inputs"
            ext_dir.mkdir()
            job2 = root / "job2"
            job2.mkdir()
            os.symlink(ext_dir, job2 / "inputs")
            self.assertTrue(jobs_mod.worker_locked(str(job2)))
            with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}, clear=False):
                self.assertEqual(film._posix_worker_lock_path(job2), job2 / "inputs" / "worker.lock")
                with self.assertRaises(RuntimeError):
                    with film.hold_posix_worker_lock(job2):
                        pass
            self.assertFalse((ext_dir / "worker.lock").exists())

            runner = jobs_mod.Jobs(root, root / ".wb")
            self.addCleanup(runner.close)
            rec = {
                "id": "lk1", "kind": "one", "demo": True, "output_dir": str(job2),
                "created_at": "2026-11-30T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-lk1",
            }
            runner.records["lk1"] = rec
            runner.save(rec)
            runner.run(rec, {"kind": "one", "demo": True, "output_dir": str(job2), "operation": "pipeline"}, {})
            self.assertEqual(rec["status"], "failed")
            self.assertFalse((ext_dir / "worker.lock").exists())

            # 3. FIFO at inputs/worker.lock fails closed without hanging in _posix_worker_lock_path().
            job3 = root / "job3"
            (job3 / "inputs").mkdir(parents=True)
            fifo = job3 / "inputs" / "worker.lock"
            os.mkfifo(fifo)
            done = threading.Event()
            result = {}

            def _probe():
                with mock.patch.dict(os.environ, {"H3_WORKBENCH_WORKER": "0"}, clear=False):
                    result["val"] = film._posix_worker_lock_path(job3)
                done.set()

            th = threading.Thread(target=_probe, daemon=True)
            th.start()
            finished = done.wait(timeout=2.0)
            if not finished:
                # Unblock pre-fix hanging reader before failing the assertion.
                try:
                    wfd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
                    os.close(wfd)
                except OSError:
                    pass
            self.assertTrue(finished, "_posix_worker_lock_path hung on FIFO")
            self.assertEqual(result.get("val"), fifo)

    # Value: protects=workbench/jobs.py _safe_read_json_dict and _finalize_run_locked against invalid UTF-8, oversized JSON, FIFOs, and stranded /stop waiters; fails_when=invalid UTF-8 raises unhandled UnicodeDecodeError crashing GET/DELETE/finalize or skipping run_state.event.set(); why_new=existing corrupt-state tests only use invalid ASCII JSON and never invalid UTF-8 bytes or non-regular files; seam=none; no_claim=filesystem hardware I/O hangs
    def test_safe_read_json_dict_and_finalize_survive_invalid_utf8_and_oversized_state(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]
            out = root / "badutf8"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_bytes(b"\xff\xfe\xfdinvalid-utf8")
            rec = {
                "id": "utf1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-utf1",
            }
            jobs.records["utf1"] = rec
            jobs.save(rec)

            parsed, bad = jobs_mod._safe_read_json_dict(out / "state.json")
            self.assertIsNone(parsed)
            self.assertTrue(bad)

            # GET /api/jobs/<id> degrades cleanly with state_unreadable=True instead of HTTP 500.
            r_get = client.get("/api/jobs/utf1", headers=headers)
            self.assertEqual(r_get.status_code, 200)
            self.assertTrue(r_get.get_json()["state_unreadable"])

            # _finalize_run_locked ALWAYS sets run_state.event even if unsettled_tasks raises unexpectedly.
            rs = jobs_mod.RunState("op-utf1")
            jobs._run_states["utf1"] = rs
            with mock.patch.object(jobs_mod, "unsettled_tasks", side_effect=RuntimeError("boom")):
                with jobs.lock:
                    jobs._finalize_run_locked("utf1", rec, {"operation": "pipeline"}, rs, None, False)
            self.assertTrue(rs.event.is_set())
            self.assertIsNotNone(rs.outcome)
            self.assertNotIn("utf1", jobs._run_states)

            # DELETE ?force=1 with strict ack succeeds even with invalid UTF-8 state.json.
            r_del = client.delete(
                "/api/jobs/utf1?force=1",
                headers=headers,
                json={"acknowledge_unsettled": True},
            )
            self.assertEqual(r_del.status_code, 200)
            self.assertTrue(r_del.get_json()["deleted"])

            # Oversized (>10 MiB) state.json degrades cleanly without reading entire file.
            big_path = out / "big_state.json"
            with big_path.open("wb") as fh:
                fh.truncate(10 * 1024 * 1024 + 1)
            parsed_big, bad_big = jobs_mod._safe_read_json_dict(big_path)
            self.assertIsNone(parsed_big)
            self.assertTrue(bad_big)

    # Value: protects=h3ref/control.py should_pause against invalid UTF-8, symlinks, oversized control.json, and POSIX FIFOs; fails_when=invalid UTF-8 crashes active worker with UnicodeDecodeError or FIFO/symlink freezes/escapes; why_new=existing control tests only check invalid ASCII JSON and write_control_file symlinks; seam=none; no_claim=Windows named pipes
    def test_control_should_pause_handles_invalid_utf8_symlink_oversized_and_fifo(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = root / "job"
            (job / "inputs").mkdir(parents=True)
            ctrl = job / "inputs" / "control.json"
            env = {"H3_WORKBENCH_WORKER": "1", "H3_WORKBENCH_OPERATION_ID": "op-1"}

            # 1. Invalid UTF-8 degrades to False with [WARN] instead of crashing worker.
            ctrl.write_bytes(b"\xff\xfe\xfd")
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertFalse(control.should_pause(job))

            # 2. Oversized (>64 KiB) control.json degrades to False.
            with ctrl.open("wb") as fh:
                fh.truncate(64 * 1024 + 1)
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertFalse(control.should_pause(job))

            if os.name != "nt":
                # 3. Symlink control.json pointing to valid pause JSON outside job dir is ignored.
                outside = root / "outside_ctrl.json"
                outside.write_text(json.dumps({"action": "pause", "operation_id": "op-1"}), encoding="utf-8")
                ctrl.unlink()
                os.symlink(outside, ctrl)
                with mock.patch.dict(os.environ, env, clear=False):
                    self.assertFalse(control.should_pause(job))

                # 4. FIFO at inputs/control.json does not hang should_pause().
                ctrl.unlink()
                os.mkfifo(ctrl)
                done = threading.Event()
                res = {}

                def _call():
                    with mock.patch.dict(os.environ, env, clear=False):
                        res["paused"] = control.should_pause(job)
                    done.set()

                th = threading.Thread(target=_call, daemon=True)
                th.start()
                finished = done.wait(timeout=2.0)
                if not finished:
                    try:
                        wfd = os.open(str(ctrl), os.O_WRONLY | os.O_NONBLOCK)
                        os.close(wfd)
                    except OSError:
                        pass
                self.assertTrue(finished, "control.should_pause hung on FIFO")
                self.assertFalse(res.get("paused"))

    # Value: protects=workbench/jobs.py artifacts(), workbench/segments.py artifact_context(), and workbench/server.py /files/<name> against absolute/dotdot/non-whitelisted/non-dict segment-edit.json['files']; fails_when=malicious or corrupt segment-edit.json crashes GET /api/jobs/<id> or /files/ with HTTP 500 or leaks inputs/request.json; why_new=no existing test puts absolute/dotdot/null/inputs keys in segment-edit.json['files']; seam=none; no_claim=OS file permissions
    def test_pending_segment_files_blocks_traversal_non_dict_and_internal_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]
            out = root / "segart"
            (out / "inputs").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            (out / "clips" / "seg1.mp4").write_bytes(b"mp4")
            (out / "inputs" / "request.json").write_text(json.dumps({"kind": "film", "secret_path": "/abs/secret"}), encoding="utf-8")
            rec = {
                "id": "sart1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-sart1",
            }
            jobs.records["sart1"] = rec
            jobs.save(rec)

            # 1. Absolute path with '..' landing inside out_resolved + internal inputs/request.json key.
            evil_abs = str(out.resolve().parent / "other" / ".." / out.resolve().name / "clips" / "seg1.mp4")
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "r1", "applied": False, "publishing": True,
                "files": {
                    evil_abs: {"staged": "clips/seg1.mp4"},
                    "inputs/request.json": {"staged": "inputs/request.json"},
                },
            }), encoding="utf-8")
            r_get = client.get("/api/jobs/sart1", headers=headers)
            self.assertEqual(r_get.status_code, 200)
            self.assertTrue(r_get.get_json()["state_unreadable"])
            r_leak = client.get("/api/jobs/sart1/files/inputs/request.json", headers=headers)
            self.assertEqual(r_leak.status_code, 404)

            # 2. "files": null must NOT crash /api/jobs/<id>/files/<name> with HTTP 500 TypeError.
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "r1", "applied": False, "publishing": True, "files": None,
            }), encoding="utf-8")
            r_file = client.get("/api/jobs/sart1/files/clips/seg1.mp4", headers=headers)
            try:
                self.assertEqual(r_file.status_code, 200)
            finally:
                r_file.close()

    # Value: protects=workbench/references.py _finite_number OverflowError handling, scripts/prepare_downgrade.py empty-dir fail-closed guard, workbench/server.py open-folder Windows ancestor UNC junction guard, and O_BINARY flags in job_prefill/write_control_file; fails_when=10**400 crashes /prefill with 500, empty dir with unsettled flags silently downgrades, ancestor UNC junction bypasses open-folder, or O_BINARY is dropped on Windows; why_new=none of these four edge cases have existing regression tests; seam=none; no_claim=real Windows SMB network traversal
    def test_prefill_overflow_downgrade_empty_dir_ancestor_unc_and_o_binary(self):
        from h3ref import control
        from workbench import references
        import scripts.prepare_downgrade as dg_mod

        # 1. _finite_number catches OverflowError on huge integer -> /prefill returns 400 instead of 500.
        self.assertIsNone(references._finite_number(10 ** 400))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            # 2. prepare_downgrade fails closed on empty existing output_dir when has_unsettled_tasks=True.
            dg_wb = root / "dg_wb"
            (dg_wb / "jobs").mkdir(parents=True)
            empty_out = root / "empty_mount"
            empty_out.mkdir()
            (dg_wb / "jobs" / "un1.json").write_text(json.dumps({
                "id": "un1", "kind": "film", "demo": False, "status": "paused",
                "output_dir": str(empty_out), "has_unsettled_tasks": True,
            }), encoding="utf-8")
            converted, ids, blockers = dg_mod.prepare_downgrade(dg_wb, dry_run=True)
            self.assertEqual(converted, 0)
            self.assertTrue(any("un1" in b for b in blockers), blockers)

            # 3. Windows POST /open-folder rejects ancestor NTFS junction pointing to UNC share before exists()/resolve().
            rec_w = {
                "id": "wunc1", "kind": "one", "demo": False,
                "output_dir": str(root / "junc_parent" / "job_child"),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-wunc1",
            }
            jobs.records["wunc1"] = rec_w
            jobs.save(rec_w)
            junc_parent = root / "junc_parent"

            def _fake_reparse(p: Path) -> bool:
                return p == junc_parent

            with mock.patch("workbench.server._is_windows", return_value=True), \
                 mock.patch.object(control, "is_reparse_or_symlink", side_effect=_fake_reparse), \
                 mock.patch("workbench.server.os.readlink", return_value="\\\\remote-srv\\share\\job"):
                r_unc = client.post("/api/jobs/wunc1/open-folder", headers=headers, json={})
            self.assertEqual(r_unc.status_code, 400)
            self.assertEqual(r_unc.get_json()["code"], "open_folder_unsafe_target")

            # 4. job_prefill and write_control_file include os.O_BINARY when platform defines it.
            out_bin = root / "bin_job"
            (out_bin / "inputs").mkdir(parents=True)
            (out_bin / "inputs" / "request.json").write_text(json.dumps({"kind": "one", "prompt": "hi"}), encoding="utf-8")
            rec_b = {
                "id": "bin1", "kind": "one", "demo": False, "output_dir": str(out_bin),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-bin1",
            }
            jobs.records["bin1"] = rec_b
            jobs.save(rec_b)
            seen_flags = []
            real_open = os.open

            def _spy_open(path, flags, *args, **kwargs):
                seen_flags.append((str(path), flags))
                return real_open(path, flags & ~0x8000, *args, **kwargs)

            with mock.patch.object(os, "O_BINARY", 0x8000, create=True), \
                 mock.patch("workbench.server.os.open", side_effect=_spy_open), \
                 mock.patch("h3ref.control.os.open", side_effect=_spy_open):
                r_pf = client.get("/api/jobs/bin1/prefill", headers=headers)
                self.assertEqual(r_pf.status_code, 200)
                control.write_control_file(out_bin, {"action": "pause", "operation_id": "op-bin1"})
            self.assertTrue(any(p.endswith("request.json") and (fl & 0x8000) for p, fl in seen_flags), seen_flags)
            self.assertTrue(any(".control." in p and (fl & 0x8000) for p, fl in seen_flags), seen_flags)


class ShipReviewPass2SecurityAndSafetyRegressionsTest(unittest.TestCase):
    """Regressions for Step 9 Pass 2 specialist + red-team CRITICAL findings."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        st = root / ".workbench"
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            app = create_app(st, root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=workbench/segments.py artifact_context/visible_file previous/next staged-path validation; fails_when=segment-edit.json maps clips/seg1.mp4 previous/next to inputs/request.json and /files/clips/seg1.mp4 serves unredacted request.json; why_new=Pass 1 only validated pending files dict keys and left previous/next target paths unchecked; seam=none; no_claim=OS ACLs
    def test_pending_files_previous_and_next_cannot_disclose_internal_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]
            out = root / "leak_job"
            (out / "inputs").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            (out / "clips" / "seg1.mp4").write_bytes(b"real-video")
            req_path = out / "inputs" / "request.json"
            req_path.write_text(json.dumps({"kind": "film", "secret_path": "/private/host/path"}), encoding="utf-8")
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "publishing": True,
                "files": {"clips/seg1.mp4": {"previous": str(req_path), "next": str(req_path)}},
            }), encoding="utf-8")
            rec = {
                "id": "lkj1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-lkj1",
            }
            jobs.records["lkj1"] = rec
            jobs.save(rec)
            r_clip = client.get("/api/jobs/lkj1/files/clips/seg1.mp4", headers=headers)
            try:
                body = r_clip.get_data(as_text=True)
            finally:
                r_clip.close()
            self.assertNotIn("secret_path", body)
            self.assertEqual(r_clip.status_code, 404)

    # Value: protects=workbench/jobs.py artifacts(), _snapshot report.md read, and workbench/server.py /files/ against symlinked clip/prompt/frame folders and leaf symlinks; fails_when=out/clips->out/inputs or out/clips/seg1.mp4->out/inputs/request.json or out/report.md->out/inputs/request.json leaks internal JSON via artifacts(), /files/, or snapshot.report; why_new=Pass 1 only checked leaf symlinks on pending files dict and left root/globbed artifacts, parent folders, and report.md unchecked; seam=none; no_claim=Windows NTFS kernel symlink resolution (POSIX symlinks)
    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_artifact_endpoint_and_snapshot_block_leaf_and_folder_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            # 1. Direct leaf symlinks: clips/seg1.mp4 -> inputs/request.json and report.md -> inputs/request.json
            out1 = root / "sym_leaf"
            (out1 / "inputs").mkdir(parents=True)
            (out1 / "clips").mkdir(parents=True)
            req1 = out1 / "inputs" / "request.json"
            req1.write_text(json.dumps({"kind": "film", "secret_leaf": "/abs/secret1"}), encoding="utf-8")
            os.symlink(req1, out1 / "clips" / "seg1.mp4")
            os.symlink(req1, out1 / "report.md")
            rec1 = {
                "id": "syml1", "kind": "film", "demo": False, "output_dir": str(out1),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-syml1",
            }
            jobs.records["syml1"] = rec1
            jobs.save(rec1)
            r_snap1 = client.get("/api/jobs/syml1", headers=headers)
            self.assertEqual(r_snap1.status_code, 200)
            snap1 = r_snap1.get_json()
            self.assertNotIn("secret_leaf", snap1.get("report") or "")
            self.assertFalse(any(a["name"] == "clips/seg1.mp4" for a in snap1.get("artifacts") or []))
            r_file1 = client.get("/api/jobs/syml1/files/clips/seg1.mp4", headers=headers)
            try:
                self.assertEqual(r_file1.status_code, 404)
            finally:
                r_file1.close()

            # 2. Parent directory symlink: out/clips -> out/inputs must NOT expose clips/request.json
            out2 = root / "sym_dir"
            (out2 / "inputs").mkdir(parents=True)
            req2 = out2 / "inputs" / "request.json"
            req2.write_text(json.dumps({"kind": "film", "secret_dir": "/abs/secret2"}), encoding="utf-8")
            os.symlink(out2 / "inputs", out2 / "clips")
            rec2 = {
                "id": "symd1", "kind": "film", "demo": False, "output_dir": str(out2),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-symd1",
            }
            jobs.records["symd1"] = rec2
            jobs.save(rec2)
            r_snap2 = client.get("/api/jobs/symd1", headers=headers)
            self.assertEqual(r_snap2.status_code, 200)
            self.assertFalse(any(a["name"] == "clips/request.json" for a in r_snap2.get_json().get("artifacts") or []))
            r_file2 = client.get("/api/jobs/symd1/files/clips/request.json", headers=headers)
            try:
                self.assertEqual(r_file2.status_code, 404)
            finally:
                r_file2.close()

    # Value: protects=workbench/storyboard.py read_json/read_json_safe and h3ref/film.py _workbench_activity_locked against POSIX FIFOs and symlinks; fails_when=FIFO at inputs/segment-edit.json hangs GET /api/jobs/<id>, /files/, or film._workbench_activity_locked(), or symlink is trusted; why_new=Pass 1 only hardened jobs._safe_read_json_dict and left storyboard.read_json_safe and film._workbench_activity_locked using bare read_text(); seam=none; no_claim=Windows named pipes
    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_storyboard_read_json_safe_and_film_lock_reject_fifo_and_symlink_nonblocking(self):
        from h3ref import film
        from workbench import storyboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]
            out = root / "fifo_seg"
            (out / "inputs").mkdir(parents=True)
            fifo = out / "inputs" / "segment-edit.json"
            os.mkfifo(fifo)
            rec = {
                "id": "fseg1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-fseg1",
            }
            jobs.records["fseg1"] = rec
            jobs.save(rec)

            done = threading.Event()
            outcomes = {}

            def _run_checks():
                data, bad = storyboard.read_json_safe(fifo, {})
                outcomes["storyboard"] = (data, bad)
                outcomes["film_locked"] = film._workbench_activity_locked(out, skip_worker_lock=True)
                r_get = client.get("/api/jobs/fseg1", headers=headers)
                outcomes["get_status"] = r_get.status_code
                outcomes["state_unreadable"] = r_get.get_json().get("state_unreadable")
                done.set()

            th = threading.Thread(target=_run_checks, daemon=True)
            th.start()
            finished = done.wait(timeout=2.0)
            if not finished:
                try:
                    wfd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
                    os.close(wfd)
                except OSError:
                    pass
            self.assertTrue(finished, "FIFO at segment-edit.json hung storyboard/film/snapshot reader")
            self.assertEqual(outcomes["storyboard"], ({}, True))
            self.assertEqual(outcomes["film_locked"], fifo)
            self.assertEqual(outcomes["get_status"], 200)
            self.assertTrue(outcomes["state_unreadable"])

            # Valid symlink at segment-edit.json must also fail closed in storyboard.read_json_safe & film._workbench_activity_locked.
            outside = root / "outside.json"
            outside.write_text(json.dumps({"applied": True}), encoding="utf-8")
            fifo.unlink()
            os.symlink(outside, fifo)
            self.assertEqual(storyboard.read_json_safe(fifo, {}), ({}, True))
            self.assertEqual(film._workbench_activity_locked(out, skip_worker_lock=True), fifo)

    # Value: protects=workbench/server.py open_job_folder Windows multi-hop UNC reparse blocking and local verbatim drive junction (\\?\C:\...) allowlist; fails_when=chained hop1->hop2->\\attacker\share reaches exists(), or legitimate local junction returning \\?\C:\... is falsely rejected with 400; why_new=Pass 1 ancestor check only inspected 1 hop and matched \\?\C:\ with startswith('\\'); seam=none; no_claim=real Win32 os.startfile invocation
    def test_open_folder_windows_multihop_unc_blocked_and_local_verbatim_junction_allowed(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            # 1. Chained multi-hop: hop1 -> hop2 -> \\attacker\share must be blocked BEFORE exists()/resolve().
            hop1 = root / "hop1"
            hop2 = root / "hop2"
            child_chain = hop1 / "job_dir"
            rec1 = {
                "id": "wchain1", "kind": "one", "demo": False, "output_dir": str(child_chain),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-wc1",
            }
            jobs.records["wchain1"] = rec1
            jobs.save(rec1)

            links = {hop1: str(hop2), hop2: "\\\\attacker\\share\\dir"}
            with mock.patch("workbench.server._is_windows", return_value=True), \
                 mock.patch.object(control, "is_reparse_or_symlink", side_effect=lambda p: p in links), \
                 mock.patch("workbench.server.os.readlink", side_effect=lambda p: links[Path(p)]), \
                 mock.patch.object(Path, "exists", side_effect=AssertionError("must not call exists() on UNC chain")):
                r_chain = client.post("/api/jobs/wchain1/open-folder", headers=headers, json={})
            self.assertEqual(r_chain.status_code, 400)
            self.assertEqual(r_chain.get_json()["code"], "open_folder_unsafe_target")

            # 2. Local NTFS junction returning Windows verbatim drive path \\?\C:\Users\alice\work must be ALLOWED.
            local_parent = root / "local_junc"
            local_child = local_parent / "job_local"
            local_child.mkdir(parents=True)
            rec2 = {
                "id": "wloc1", "kind": "one", "demo": False, "output_dir": str(local_child),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-wl1",
            }
            jobs.records["wloc1"] = rec2
            jobs.save(rec2)
            real_readlink = os.readlink
            with mock.patch("workbench.server._is_windows", return_value=True), \
                 mock.patch.object(control, "is_reparse_or_symlink", side_effect=lambda p: Path(p) == local_parent), \
                 mock.patch(
                     "workbench.server.os.readlink",
                     side_effect=lambda p: "\\\\?\\C:\\Users\\alice\\real_work" if Path(p) == local_parent else real_readlink(p),
                 ), \
                 mock.patch("workbench.server.os.startfile", create=True) as m_start:
                r_loc = client.post("/api/jobs/wloc1/open-folder", headers=headers, json={})
            self.assertEqual(r_loc.status_code, 200, r_loc.get_data(as_text=True))
            m_start.assert_called_once()

    # Value: protects=scripts/prepare_downgrade.py and workbench/jobs.py delete() against stale applied inputs/frame-edit.json masking missing state.json on records with unsettled/unreadable flags; fails_when=stale applied frame-edit.json bypasses missing-state refusal and mutates/deletes unsettled job; why_new=Pass 1 guard required frame-edit.json to also be absent, which is false for any job that ever applied a frame edit; seam=none; no_claim=external disk sync
    def test_stale_applied_frame_edit_cannot_bypass_missing_state_guard_in_downgrade_or_delete(self):
        import scripts.prepare_downgrade as dg_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            out = root / "stale_applied_out"
            (out / "inputs").mkdir(parents=True)
            # Stale applied frame-edit.json remains permanently on disk after any single-frame edit; state.json is missing.
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({"applied": True, "key": "s1-1"}), encoding="utf-8")

            # 1. prepare_downgrade must refuse conversion.
            dg_wb = root / "dg_wb"
            (dg_wb / "jobs").mkdir(parents=True)
            (dg_wb / "jobs" / "sa1.json").write_text(json.dumps({
                "id": "sa1", "kind": "film", "demo": False, "status": "paused",
                "output_dir": str(out), "has_unsettled_tasks": True,
            }), encoding="utf-8")
            converted, ids, blockers = dg_mod.prepare_downgrade(dg_wb, dry_run=True)
            self.assertEqual(converted, 0)
            self.assertTrue(any("sa1" in b for b in blockers), blockers)

            # 2. DELETE /api/jobs/<id> without force+ack must also refuse.
            rec = {
                "id": "sa1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-sa1",
                "has_unsettled_tasks": True,
            }
            jobs.records["sa1"] = rec
            jobs.save(rec)
            r_del = client.delete("/api/jobs/sa1", headers=headers)
            self.assertEqual(r_del.status_code, 400)
            self.assertEqual(r_del.get_json()["code"], "job_delete_unsettled_tasks")


class ShipReviewPass3ABRegressionsTest(unittest.TestCase):
    def _make_app(self, root: Path):
        from workbench.server import create_app

        app = create_app(storage=root / ".workbench", env_path=root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        client = app.test_client()
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, client, headers

    # Value: protects=workbench/segments.py mutation and worker guards against fail-open on corrupt/symlinked segment-edit.json, staged state, or state.json; fails_when=corrupt pending/staged/root state passes require_committed_publication, _ensure_no_locked_segments, regeneration_plan, prepare_rewrite_*, preflight, or _regenerate; why_new=Pass 1/2 switched read_context to _read_json_safe without wiring state_unreadable/staged_bad checks into mutating guards; seam=none; no_claim=live ffmpeg execution
    def test_segments_mutation_guards_fail_closed_on_corrupt_or_symlinked_state(self):
        from workbench import segments
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=2)
            out = root / "seg_failopen"
            (out / "inputs").mkdir(parents=True)
            (out / "clips").mkdir()
            (out / "clips" / "seg1.mp4").write_bytes(b"fake-mp4")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": True, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "assemble", "segment": 1, "film": script,
            }

            # 1. Corrupt inputs/segment-edit.json must fail closed in require_committed_publication,
            #    _ensure_no_locked_segments, regeneration_plan, prepare_rewrite_segment, prepare_rewrite_prompts.
            (out / "inputs" / "segment-edit.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(InputError):
                segments.require_committed_publication(req)
            ctx = segments.read_context(req)
            with self.assertRaises(InputError):
                segments._ensure_no_locked_segments(req, ctx)
            with self.assertRaises(InputError):
                segments.regeneration_plan(req, 1, None)
            with self.assertRaises(InputError):
                segments.prepare_rewrite_segment(req, 1)
            with self.assertRaises(InputError):
                segments.prepare_rewrite_prompts(req, scope="all")

            # 2. Corrupt staged inputs/segment-<rev>/state.json must also fail closed in require_committed_publication.
            rev = "a" * 32
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": rev, "applied": False}),
                encoding="utf-8",
            )
            staged_dir = out / "inputs" / f"segment-{rev}"
            staged_dir.mkdir(parents=True)
            (staged_dir / "state.json").write_text("{corrupt-staged", encoding="utf-8")
            with self.assertRaises(InputError):
                segments.require_committed_publication(req)

            # 3. Corrupt root state.json must fail closed in _regenerate() rather than discarding unreadable flag.
            (staged_dir / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            ver = segments.clip_version(out / "clips" / "seg1.mp4", out)
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": rev, "version": ver, "applied": False, "previous": {}}),
                encoding="utf-8",
            )
            (out / "state.json").write_text("{corrupt-root", encoding="utf-8")
            with self.assertRaises(InputError):
                segments._regenerate({**req, "operation": "segment", "segment_revision": rev})

    # Value: protects=workbench/storyboard.py review_state(strict=True) and workbench/jobs.py _sync_completed_outputs_on_zero_exit/restart against failing open and overwriting inputs/review.json when state.json or review.json is corrupt; fails_when=corrupt state.json/review.json settles as succeeded or clobbers inputs/review.json with empty dirty_segments; why_new=review_state switched to read_json_safe without strict mode for mutating paths; seam=none; no_claim=live ffmpeg execution
    def test_review_state_strict_and_zero_exit_sync_fail_closed_without_clobbering_review_json(self):
        from workbench import jobs as jobs_mod, storyboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "rev_corrupt"
            (out / "inputs").mkdir(parents=True)
            script = _sample_film(root, shots=2)
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "film": script,
            }
            rec = {"id": "rc1", "kind": "film", "demo": False, "output_dir": str(out), "status": "running", "lang": "en"}

            # 1. Corrupt inputs/review.json must raise in strict review_state() and _sync_completed_outputs_on_zero_exit(),
            #    preserving the corrupt file instead of clobbering it with {'dirty_segments': []}.
            raw_corrupt = "{corrupt-review-marker"
            (out / "inputs" / "review.json").write_text(raw_corrupt, encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            with self.assertRaises(OSError):
                storyboard.review_state(out, strict=True)
            with self.assertRaises(OSError):
                runner._sync_completed_outputs_on_zero_exit(req, rec, "en", best_effort=False)
            self.assertEqual((out / "inputs" / "review.json").read_text(encoding="utf-8"), raw_corrupt)

            # 2. Valid review.json + corrupt state.json must raise in _sync_completed_outputs_on_zero_exit(best_effort=False)
            #    and must NOT overwrite inputs/review.json.
            good_rev = json.dumps({"confirmed_version": "keep-me", "dirty_segments": [1]})
            (out / "inputs" / "review.json").write_text(good_rev, encoding="utf-8")
            (out / "state.json").write_text("{corrupt-state", encoding="utf-8")
            with self.assertRaises(OSError):
                runner._sync_completed_outputs_on_zero_exit(req, rec, "en", best_effort=False)
            self.assertEqual(json.loads((out / "inputs" / "review.json").read_text(encoding="utf-8"))["dirty_segments"], [1])

    # Value: protects=workbench/jobs.py available() and delete() against an archived succeeded job directory with PermissionError bricking the whole POSIX workbench; fails_when=PermissionError in archived worker.lock blocks unrelated new jobs with alive or blocks force-deleting the archived record; why_new=worker_locked() conflated EAGAIN with PermissionError across all historical records; seam=none; no_claim=Windows ACL semantics (POSIX-only)
    @unittest.skipIf(os.name == "nt", "POSIX flock & chmod permissions")
    def test_unreadable_archived_job_dir_does_not_brick_posix_workbench_and_allows_force_delete(self):
        import fcntl
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            arch_out = root / "archived_perm"
            (arch_out / "inputs").mkdir(parents=True)
            (arch_out / "inputs" / "worker.lock").write_bytes(b"")
            rec = {
                "id": "arch1", "kind": "one", "demo": False, "output_dir": str(arch_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-arch1",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            jobs.records["arch1"] = rec
            jobs.save(rec)

            # Simulate PermissionError on archived output_dir/inputs/worker.lock.
            orig_open = jobs_mod.control.open_safe_posix_worker_lock
            def _perm_denied(d, create=False):
                if Path(d) == arch_out:
                    raise PermissionError("EACCES on archived mount")
                return orig_open(d, create=create)

            with mock.patch.object(jobs_mod.control, "open_safe_posix_worker_lock", side_effect=_perm_denied):
                # 1. Global available() must NOT be bricked by an unreadable archived succeeded job!
                jobs.available()
                # 2. Force-deleting that archived record with acknowledgement must succeed (not 409 job_delete_active).
                r_force = client.delete(
                    "/api/jobs/arch1?force=1",
                    headers=headers,
                    json={"acknowledge_unsettled": True},
                )
                self.assertEqual(r_force.status_code, 200, r_force.get_data(as_text=True))
                self.assertTrue(r_force.get_json()["deleted"])

            # 3. Contrast: a genuinely held flock on a settled job STILL blocks both available() and delete(force=1).
            held_out = root / "held_settled"
            (held_out / "inputs").mkdir(parents=True)
            lock_file = held_out / "inputs" / "worker.lock"
            lock_file.write_bytes(b"")
            rec2 = {
                "id": "held1", "kind": "one", "demo": False, "output_dir": str(held_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-held1",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            jobs.records["held1"] = rec2
            jobs.save(rec2)
            lfd = os.open(str(lock_file), os.O_RDWR)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(jobs_mod.InputError) as err:
                    jobs.available()
                self.assertEqual(err.exception.key, "alive")
                r_held_del = client.delete(
                    "/api/jobs/held1?force=1",
                    headers=headers,
                    json={"acknowledge_unsettled": True},
                )
                self.assertEqual(r_held_del.status_code, 400)
                self.assertEqual(r_held_del.get_json()["code"], "job_delete_active")
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)

    # Value: protects=workbench/jobs.py Jobs.resume() against corrupt/directory-replaced .log files blocking recovery of paid remote tasks; fails_when=resume() calls snapshot(include_logs=True) and raises JobLogUnsafeError before inspecting state.json; why_new=all prior resume tests had healthy .log files; seam=none; no_claim=live provider polling
    def test_resume_uses_include_logs_false_so_corrupt_log_never_blocks_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("RUNNINGHUB_API_KEY=rh-key-1234567890\n", encoding="utf-8")
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            out = root / "corrupt_log_job"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "output_dir": str(out), "lang": "en",
                "prompt": "recover me", "seconds": 5, "aspect": "9:16", "images": [],
            }), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "task": "rh-paid-777", "provider": "runninghub", "h3": "prompt h3",
            }), encoding="utf-8")
            rec = {
                "id": "badlog1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-bl1",
            }
            jobs.records["badlog1"] = rec
            jobs.save(rec)
            # Replace .log file with a directory to force JobLogUnsafeError on include_logs=True.
            (jobs.storage / "jobs" / "badlog1.log").mkdir(parents=True, exist_ok=True)

            with mock.patch.object(jobs, "launch") as m_launch:
                resp = client.post(
                    "/api/jobs/badlog1/resume",
                    headers=headers,
                    json={"intent": "retrieve_only", "operation_id": "op-bl1"},
                )
            self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
            self.assertEqual(resp.get_json()["status"], "queued")
            m_launch.assert_called_once()

    # Value: protects=workbench/jobs.py zero-exit status for retrieve_only sibling frame with preserved frame-edit draft AND _compute_recovery for mixed task_pending + submission_unknown segments; fails_when=retrieve_only settles status='succeeded' with operation='frame' deadlocking /resume & /continue, or submission_unknown on seg 2 hides retrieve_only for seg 1; why_new=prior retrieve_only tests never ran _sync_completed_outputs_on_zero_exit on operation='frames' with _restore_operation='frame' or checked snapshot recovery_action with mixed seg states; seam=none; no_claim=live UI click
    def test_retrieve_only_sibling_frame_with_preserved_draft_settles_paused_and_mixed_unknown_shows_retrieve_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            # 1. retrieve_only draining sibling frame with preserved unapplied frame-edit.json must settle 'paused'.
            out = root / "draft_keep"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "new manual draft", "revision": "b" * 32, "applied": False,
            }), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "operation": "frames", "drain_only": True, "_restore_operation": "frame",
            }
            rec = {"id": "dk1", "kind": "film", "demo": False, "output_dir": str(out), "status": "running", "lang": "en"}
            settled = jobs._sync_completed_outputs_on_zero_exit(req, rec, "en", best_effort=False)
            self.assertEqual(settled, "paused")

            # 2. Film with seg 1 task_pending + seg 2 submission_unknown must expose recovery_action='retrieve_only'
            #    while preserving blocking_target for seg 2!
            script = _sample_film(root, shots=4)
            for idx, s in enumerate(script["shots"]):
                s["start"] = idx * 6.0
                s["end"] = (idx + 1) * 6.0
            p_out = root / "mixed_seg"
            (p_out / "inputs").mkdir(parents=True)
            (p_out / "frames").mkdir(parents=True)
            for shot_i in range(1, 5):
                seg_i = 1 if shot_i <= 2 else 2
                (p_out / "frames" / f"s{seg_i}-{shot_i}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (p_out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (p_out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "output_dir": str(p_out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "film": script,
            }), encoding="utf-8")
            (p_out / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": "v1", "dirty_segments": []}), encoding="utf-8")
            (p_out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"task": "rh-task-1", "provider": "runninghub"},
                    "1": {"submission_unknown": True, "provider": "comfyui"},
                },
            }), encoding="utf-8")
            rec2 = {
                "id": "mix1", "kind": "film", "demo": False, "output_dir": str(p_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-mix1",
            }
            jobs.records["mix1"] = rec2
            jobs.save(rec2)
            snap = client.get("/api/jobs/mix1", headers=headers).get_json()
            self.assertEqual(snap["recovery_action"], "retrieve_only")
            self.assertEqual(snap["blocking_target"], {"kind": "segment", "key_or_number": 2})

    # Value: protects=Jobs.delete(), Jobs._snapshot(), unsettled_tasks(), and scripts/prepare_downgrade.py against state_unreadable bypass on empty mountpoints, missing frame-edit.json, offline output_dir, and symlinked out/inputs parent directory; fails_when=delete drops state_unreadable job without force, snapshot clobbers unsettled/unreadable to False when offline, or symlinked out/inputs hides pending tasks; why_new=Pass 2 only tested leaf symlinks and has_unsettled_tasks=True on delete; seam=none; no_claim=real Win32 NTFS junctions
    def test_delete_snapshot_unsettled_and_downgrade_fail_closed_on_parent_symlinks_and_offline_dirs(self):
        import scripts.prepare_downgrade as dg_mod
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            # 1. Empty existing dir + has_unsettled_tasks=False + state_unreadable=True must block DELETE without force.
            empty_out = root / "empty_unr"
            empty_out.mkdir()
            rec_unr = {
                "id": "unr1", "kind": "film", "demo": False, "output_dir": str(empty_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-unr1",
                "has_unsettled_tasks": False, "state_unreadable": True,
            }
            jobs.records["unr1"] = rec_unr
            jobs.save(rec_unr)
            r_del = client.delete("/api/jobs/unr1", headers=headers)
            self.assertEqual(r_del.status_code, 400)
            self.assertEqual(r_del.get_json()["code"], "job_delete_unsettled_tasks")

            # 2. Missing/offline output_dir must NOT clobber persisted has_unsettled_tasks/state_unreadable in GET /api/jobs/<id>.
            offline_out = root / "unmounted_drive"
            rec_off = {
                "id": "off1", "kind": "film", "demo": False, "output_dir": str(offline_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-off1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            jobs.records["off1"] = rec_off
            jobs.save(rec_off)
            snap_off = client.get("/api/jobs/off1", headers=headers).get_json()
            self.assertTrue(snap_off["output_dir_missing"])
            self.assertTrue(snap_off["has_unsettled_tasks"])
            self.assertTrue(snap_off["state_unreadable"])

            # 3. Root state.json exists, operation='frame', has_unsettled_tasks=True, but inputs/frame-edit.json vanished -> block DELETE!
            fe_gone = root / "fe_gone"
            (fe_gone / "inputs").mkdir(parents=True)
            (fe_gone / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec_fg = {
                "id": "feg1", "kind": "film", "demo": False, "output_dir": str(fe_gone),
                "created_at": "2026-11-30T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frame", "operation_id": "op-fg1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            jobs.records["feg1"] = rec_fg
            jobs.save(rec_fg)
            r_fg = client.delete("/api/jobs/feg1", headers=headers)
            self.assertEqual(r_fg.status_code, 400)
            self.assertEqual(r_fg.get_json()["code"], "job_delete_unsettled_tasks")

            # 4. Symlinked out/inputs -> external dir must mark unreadable=True in unsettled_tasks(),
            #    _snapshot(), AND prepare_downgrade._find_errorless_pending_frames()!
            if os.name != "nt":
                ext_inputs = root / "ext_inputs"
                ext_inputs.mkdir()
                (ext_inputs / "request.json").write_text(json.dumps({
                    "kind": "one", "prompt": "SECRET_EXT", "demo": False,
                }), encoding="utf-8")
                sym_out = root / "sym_inputs_job"
                sym_out.mkdir()
                (sym_out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                os.symlink(ext_inputs, sym_out / "inputs")
                _, unr_ut = jobs_mod.unsettled_tasks(sym_out, "film")
                self.assertTrue(unr_ut)
                _, unr_dg = dg_mod._find_errorless_pending_frames(sym_out)
                self.assertTrue(unr_dg)
                rec_sym = {
                    "id": "sym1", "kind": "one", "demo": False, "output_dir": str(sym_out),
                    "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                    "lang": "en", "operation": "pipeline", "operation_id": "op-sym1",
                }
                jobs.records["sym1"] = rec_sym
                jobs.save(rec_sym)
                snap_sym = client.get("/api/jobs/sym1", headers=headers).get_json()
                self.assertTrue(snap_sym["state_unreadable"])
                self.assertNotIn("SECRET_EXT", str(snap_sym.get("title") or ""))

    # Value: protects=workbench/jobs.py _restore_drain_operation_if_needed() and _sync_completed_outputs_on_zero_exit() (one) against POSIX FIFO deadlock and symlink overwrite under global Jobs.lock; fails_when=FIFO at request.json/state.json blocks startup or zero-exit sync, or symlink at request.tmp/report.md overwrites external file; why_new=Pass 2 hardened safe_read_json callers but left raw Path.read_text/write_text in _restore_drain_operation_if_needed and kind=one zero-exit sync; seam=none; no_claim=Windows named pipes
    @unittest.skipIf(os.name == "nt", "POSIX FIFO & symlink test")
    def test_restore_drain_and_zero_exit_sync_reject_fifo_and_symlink_under_lock(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. FIFO at inputs/request.json during Jobs.__init__ crash recovery must NOT hang!
            out1 = root / "fifo_req_out"
            (out1 / "inputs").mkdir(parents=True)
            (out1 / "inputs" / "frame-edit.json").write_text(json.dumps({"applied": False}), encoding="utf-8")
            fifo_req = out1 / "inputs" / "request.json"
            os.mkfifo(fifo_req)
            st1 = root / "st1"
            (st1 / "jobs").mkdir(parents=True)
            (st1 / "jobs" / "fr1.json").write_text(json.dumps({
                "id": "fr1", "kind": "film", "demo": False, "output_dir": str(out1),
                "status": "running", "operation": "frames", "operation_id": "op-fr1",
            }), encoding="utf-8")
            done = threading.Event()
            created_runners = []
            def _boot():
                r = jobs_mod.Jobs(root, st1)
                created_runners.append(r)
                done.set()
            th = threading.Thread(target=_boot, daemon=True)
            th.start()
            ok = done.wait(timeout=2.0)
            if not ok:
                try:
                    wfd = os.open(str(fifo_req), os.O_WRONLY | os.O_NONBLOCK)
                    os.close(wfd)
                except OSError:
                    pass
            else:
                self.addCleanup(created_runners[0].close)
            self.assertTrue(ok, "Jobs.__init__ hung on FIFO at inputs/request.json")

            # 2. Pre-planted symlink at inputs/request.tmp must NEVER overwrite external file via write_json / restore!
            out2 = root / "sym_tmp_out"
            (out2 / "inputs").mkdir(parents=True)
            outside = root / "do_not_clobber.txt"
            outside.write_text("KEEP_ME", encoding="utf-8")
            (out2 / "inputs" / "frame-edit.json").write_text(json.dumps({"applied": False}), encoding="utf-8")
            (out2 / "inputs" / "request.json").write_text(json.dumps({"_restore_operation": "frame"}), encoding="utf-8")
            os.symlink(outside, out2 / "inputs" / "request.tmp")
            rec2 = {"id": "st2", "operation": "frames"}
            jobs_mod.Jobs._restore_drain_operation_if_needed(out2, rec2)
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP_ME")

            # 3. Symlink at report.md during kind='one' zero-exit sync must NOT overwrite external file!
            runner = jobs_mod.Jobs(root, root / "st3")
            self.addCleanup(runner.close)
            out3 = root / "sym_rep_out"
            (out3 / "inputs").mkdir(parents=True)
            (out3 / "state.json").write_text(json.dumps({"cny": 1.0, "run_s": 5.0}), encoding="utf-8")
            outside2 = root / "do_not_clobber_report.txt"
            outside2.write_text("KEEP_REPORT", encoding="utf-8")
            os.symlink(outside2, out3 / "report.md")
            with self.assertRaises(OSError):
                runner._sync_completed_outputs_on_zero_exit(
                    {"kind": "one", "demo": False},
                    {"output_dir": str(out3)},
                    "en",
                    best_effort=False,
                )
            self.assertEqual(outside2.read_text(encoding="utf-8"), "KEEP_REPORT")

    # Value: protects=request size parity (Jobs.create <= 10 MiB), job_prefill >4300-digit ValueError->400, open_job_folder Windows NT object-namespace blocking, _bg_stop fallback RunOutcome unsettled flags, prepare_downgrade non-string output_dir, preflight drain_only ComfyUI needs_pool, and storyboard/film pause re-check before invalidate_segments; fails_when=any of these 7 boundary contracts fails open or crashes with 500/TypeError; why_new=surfaced by Pass 3 cross-model adversarial and Codex reviews; seam=none; no_claim=real Win32 kernel
    def test_create_enforces_safe_json_size_parity_nt_namespace_blocked_and_minor_hardening(self):
        import scripts.prepare_downgrade as dg_mod
        from h3ref import control, film
        from workbench import inputs as wb_inputs, jobs as jobs_mod, server as wb_server, storyboard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            jobs = app.extensions["jobs"]

            # 1. Jobs.create() rejects payload whose serialized request.json exceeds control.SAFE_JSON_MAX_BYTES before mkdir/launch!
            huge_out = root / "huge_job"
            huge_prompt = "x" * (control.SAFE_JSON_MAX_BYTES + 1024)
            with mock.patch.object(jobs, "launch") as m_launch:
                r_huge = client.post("/api/jobs", headers=headers, json={
                    "kind": "one", "demo": True, "output_dir": str(huge_out), "prompt": huge_prompt,
                })
            self.assertEqual(r_huge.status_code, 400, r_huge.get_data(as_text=True))
            m_launch.assert_not_called()
            self.assertFalse(huge_out.exists())

            # 2. job_prefill() returns 400 job_prefill_corrupt (not 500) on >4300-digit integer ValueError.
            pf_out = root / "huge_int_pf"
            (pf_out / "inputs").mkdir(parents=True)
            (pf_out / "inputs" / "request.json").write_text('{"seed": ' + ('9' * 5000) + '}', encoding="utf-8")
            rec_pf = {
                "id": "pfint1", "kind": "one", "demo": False, "output_dir": str(pf_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-pfi",
            }
            jobs.records["pfint1"] = rec_pf
            jobs.save(rec_pf)
            r_pf = client.get("/api/jobs/pfint1/prefill", headers=headers)
            self.assertEqual(r_pf.status_code, 400)
            self.assertEqual(r_pf.get_json()["code"], "job_prefill_corrupt")

            # 3. _parse_safe_windows_reparse_target blocks NT kernel object-manager prefixes.
            link_p = Path("/tmp/junc")
            for target in (
                "\\Device\\Mup\\attacker\\share",
                "\\Device\\LanmanRedirector\\attacker\\share",
                "\\Global??\\UNC\\attacker\\share",
                "\\DosDevices\\UNC\\attacker\\share",
            ):
                self.assertIsNone(wb_server._parse_safe_windows_reparse_target(target, link_p), target)

            # 4. _bg_stop error path forwards has_unsettled_tasks/state_unreadable/has_submission_unknown into fallback RunOutcome.
            bg_out = root / "bg_err"
            (bg_out / "inputs").mkdir(parents=True)
            (bg_out / "state.json").write_text(json.dumps({"submission_unknown": True, "provider": "runninghub"}), encoding="utf-8")
            rec_bg = {
                "id": "bge1", "kind": "one", "demo": False, "output_dir": str(bg_out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-bge1", "pid": 44441,
            }
            jobs.records["bge1"] = rec_bg
            jobs.save(rec_bg)
            rs_bg = jobs_mod.RunState("op-bge1")
            jobs._run_states["bge1"] = rs_bg
            ch_bg = mock.Mock(pid=44441)
            ch_bg.poll.return_value = None
            jobs.children["bge1"] = ch_bg
            with mock.patch.object(jobs_mod, "SUBMISSION_STOP_GRACE_MAX_SECONDS", 0.05), \
                 mock.patch.object(jobs_mod, "stop_child", side_effect=OSError("kill failed")):
                jobs.stop("bge1", operation_id="op-bge1", wait_seconds=1.0)
            self.assertIsNotNone(rs_bg.outcome)
            self.assertTrue(rs_bg.outcome.has_unsettled_tasks)
            self.assertTrue(rs_bg.outcome.has_submission_unknown)

            # 5. prepare_downgrade handles non-string output_dir as a blocker (no unhandled TypeError).
            dg_wb = root / "dg_nonstr"
            (dg_wb / "jobs").mkdir(parents=True)
            (dg_wb / "jobs" / "bad1.json").write_text(json.dumps({
                "id": "bad1", "kind": "film", "status": "paused", "output_dir": 12345,
            }), encoding="utf-8")
            converted, _, blockers = dg_mod.prepare_downgrade(dg_wb, dry_run=True)
            self.assertEqual(converted, 0)
            self.assertTrue(any("bad1" in b for b in blockers), blockers)

            # 6. preflight(drain_only=True) wraps drain_video_env() for ComfyUI even when needs_pool=True.
            cm_out = root / "comfy_drain"
            (cm_out / "inputs").mkdir(parents=True)
            (cm_out / "state.json").write_text(json.dumps({"task": "p-1", "provider": "comfyui", "h3": "prompt h3"}), encoding="utf-8")
            cm_req = {
                "kind": "one", "demo": False, "output_dir": str(cm_out),
                "prompt": "prompt text", "drain_only": True, "operation": "pipeline",
            }
            # Invalid COMFYUI_PRESET should be neutralized by drain_video_env when drain_only=True!
            bad_env = {
                "VIDEO_PROVIDER": "comfyui",
                "COMFYUI_URL": "http://127.0.0.1:8188",
                "COMFYUI_API_KEY": "test-key",
                "COMFYUI_PRESET": "broken_preset_value",
            }
            wb_inputs.preflight(cm_req, bad_env)

            # 7. storyboard.run() re-checks pause right before invalidate_segments() so mid-plan pause never deletes clips.
            sb_out = root / "sb_pause_reset"
            (sb_out / "inputs").mkdir(parents=True)
            script_sb = _sample_film(root, shots=2)
            (sb_out / "inputs" / "film.json").write_text(json.dumps(script_sb), encoding="utf-8")
            sb_req = {
                "kind": "film", "demo": False, "output_dir": str(sb_out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "redo": [1], "reset_applied": False, "film": script_sb,
            }
            calls = {"n": 0}
            def _pause_arrives_mid_plan(*_a, **_kw):
                calls["n"] += 1
                return calls["n"] >= 2
            with mock.patch.object(control, "should_pause", side_effect=_pause_arrives_mid_plan), \
                 mock.patch.object(film, "unaffected_segment_blocker", return_value=None), \
                 mock.patch.object(film, "invalidate_segments") as m_inv, \
                 mock.patch.object(film, "run", side_effect=control.JobPaused()):
                with self.assertRaises(control.JobPaused):
                    storyboard.run(sb_req)
            m_inv.assert_not_called()

    # Value: protects=workbench/jobs.py _bg_stop adaptive submission_unknown grace window scaling beyond 500ms when wait_seconds allows; fails_when=_bg_stop kills worker at 500ms while submit response persists task_id at 0.8s; why_new=previous 0.5s hardcoded grace dropped task_id on realistic 1-3s provider submit responses; seam=none; no_claim=live provider latency
    def test_stop_submission_unknown_grace_scales_with_wait_seconds_and_warns_on_expiry(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "grace_scale"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({"submission_unknown": True, "provider": "runninghub"}), encoding="utf-8")
            rec = {
                "id": "gsc1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-gsc1", "pid": 45451,
            }
            runner.records["gsc1"] = rec
            runner.save(rec)
            rs = jobs_mod.RunState("op-gsc1")
            runner._run_states["gsc1"] = rs
            child = mock.Mock(pid=45451)
            child.poll.return_value = None
            runner.children["gsc1"] = child

            t_start = time.monotonic()
            saw_task_before_kill = {"ok": False}

            def _slow_submit_unsettled(_d, _k):
                # Task ID lands at 0.75s (> old 0.5s hardcoded cap, < scaled grace for wait_seconds=3.0).
                if time.monotonic() - t_start >= 0.75:
                    (out / "state.json").write_text(
                        json.dumps({"task": "rh-late-999", "submission_unknown": False, "provider": "runninghub"}),
                        encoding="utf-8",
                    )
                    return [{"kind": "clip", "state": "task_pending", "task_id": "rh-late-999"}], False
                return [{"kind": "clip", "state": "submission_unknown", "task_id": None}], False

            def _stop_child(_ch):
                st = json.loads((out / "state.json").read_text(encoding="utf-8"))
                saw_task_before_kill["ok"] = (st.get("task") == "rh-late-999" and not st.get("submission_unknown"))
                with runner.lock:
                    rec.update(status="stopped", error=None)
                    runner.children.pop("gsc1", None)
                    rs.outcome = jobs_mod.RunOutcome("gsc1", "stopped", "op-gsc1", has_unsettled_tasks=True, has_submission_unknown=False)
                    rs.event.set()

            with mock.patch.object(jobs_mod, "unsettled_tasks", side_effect=_slow_submit_unsettled), \
                 mock.patch.object(jobs_mod, "stop_child", side_effect=_stop_child):
                code, payload = runner.stop("gsc1", operation_id="op-gsc1", wait_seconds=3.0)
            self.assertEqual(code, 200)
            self.assertTrue(saw_task_before_kill["ok"], "stop_child fired before 0.75s task_id persisted")
            self.assertFalse(payload.get("has_submission_unknown"))

    # Value: protects=workbench/jobs.py PID reuse identity verification AND Jobs.__init__ recovery of status='stopping' orphan workers; fails_when=unrelated reused PID locks out available() after crash, or server restart during status='stopping' flips job to interrupted and rejects retried /stop with 400; why_new=prior startup recovery lacked process creation identity and always flipped stopping->interrupted; seam=none; no_claim=real Windows TerminateProcess
    def test_pid_reuse_identity_guard_and_stopping_crash_recovery(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. PID reuse: crashed record has pid=77777 with pid_identity='posix:OLD_TIME',
            #    while live unrelated process 77777 has 'posix:NEW_TIME' -> MUST NOT block available()!
            st1 = root / "st_reuse"
            (st1 / "jobs").mkdir(parents=True)
            out1 = root / "reused_out"
            (out1 / "inputs").mkdir(parents=True)
            (st1 / "jobs" / "reu1.json").write_text(json.dumps({
                "id": "reu1", "kind": "one", "demo": False, "output_dir": str(out1),
                "created_at": "2026-11-30T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-reu1",
                "pid": 77777, "pid_identity": "posix:OLD_START_TIME",
            }), encoding="utf-8")
            with mock.patch.object(jobs_mod, "worker_locked", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", side_effect=lambda p: p == 77777), \
                 mock.patch.object(jobs_mod, "process_alive", side_effect=lambda p: p == 77777), \
                 mock.patch.object(jobs_mod, "capture_process_identity", return_value="posix:NEW_UNRELATED_TIME"):
                r1 = jobs_mod.Jobs(root, st1)
                self.addCleanup(r1.close)
                self.assertEqual(r1.records["reu1"]["status"], "interrupted")
                self.assertNotIn("pid", r1.records["reu1"])
                r1.available()  # Must not raise alive!

            # 2. Server restart during status='stopping' with verified live worker (matching pid_identity):
            #    must keep status='stopping', terminate verified orphan worker, settle to 'stopped',
            #    and let retried POST /stop with the same operation_id return 200 stopped!
            st2 = root / "st_stopping"
            (st2 / "jobs").mkdir(parents=True)
            out2 = root / "stopping_out"
            (out2 / "inputs").mkdir(parents=True)
            (st2 / "jobs" / "stp1.json").write_text(json.dumps({
                "id": "stp1", "kind": "one", "demo": True, "output_dir": str(out2),
                "created_at": "2026-11-30T00:00:00+0000", "status": "stopping", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-stp1",
                "pid": 66666, "pid_identity": "posix:REAL_WORKER_TIME",
            }), encoding="utf-8")
            killed = threading.Event()
            alive_flag = {"v": True}

            def _fake_terminate(pid, expected_id, out_dir, *, expected_operation_id):
                self.assertEqual(pid, 66666)
                self.assertEqual(expected_id, "posix:REAL_WORKER_TIME")
                self.assertEqual(expected_operation_id, "op-stp1")
                alive_flag["v"] = False
                killed.set()

            with mock.patch.object(jobs_mod, "worker_locked", side_effect=lambda _d: alive_flag["v"]), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", side_effect=lambda _p: alive_flag["v"]), \
                 mock.patch.object(jobs_mod, "process_alive", side_effect=lambda _p: alive_flag["v"]), \
                 mock.patch.object(jobs_mod, "capture_process_identity", side_effect=lambda _p: "posix:REAL_WORKER_TIME" if alive_flag["v"] else None), \
                 mock.patch.object(jobs_mod, "_terminate_verified_orphan", side_effect=_fake_terminate):
                r2 = jobs_mod.Jobs(root, st2)
                self.addCleanup(r2.close)
                code, body = r2.stop("stp1", operation_id="op-stp1", wait_seconds=2.0)
            self.assertTrue(killed.is_set())
            self.assertEqual(code, 200)
            self.assertEqual(body["status"], "stopped")
            self.assertNotIn("pid", r2.records["stp1"])


class ShipReviewPass1HardeningRegressionsTest(unittest.TestCase):
    """Regressions for Pass 1 security, drain_only preflight, and HTTP errorhandler findings."""

    # Value: protects=symlinked kind=one clip.mp4 and symlinked out/inputs fail closed across unsettled_tasks, recovery, resume, and summary; fails_when=is_file() or raw out/inputs/request.json bypasses symlink guards; why_new=existing symlink tests cover film artifacts and state.json but not kind=one clip.mp4 or _compute_disk_summary; seam=none; no_claim=POSIX symlink semantics only (skipped on platforms without symlink support)
    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_symlinked_one_clip_and_inputs_fail_closed(self):
        from workbench import jobs as jobs_mod
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            ext_clip = outside / "real.mp4"
            ext_clip.write_bytes(b"FAKE_MP4")
            ext_inputs = outside / "inputs"
            ext_inputs.mkdir()
            (ext_inputs / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "prompt": "EXTERNAL SECRET TITLE",
                "seconds": 5, "aspect": "9:16", "operation": "pipeline",
            }), encoding="utf-8")

            # 1. Symlinked clip.mp4 with task + cny must still be treated as unsettled (not complete).
            st = root / "st"
            (st / "jobs").mkdir(parents=True)
            out1 = root / "one_sym"
            (out1 / "inputs").mkdir(parents=True)
            (out1 / "state.json").write_text(json.dumps({"task": "rh-live-1", "cny": 0.15}), encoding="utf-8")
            os.symlink(ext_clip, out1 / "clip.mp4")

            blocking, unreadable = jobs_mod.unsettled_tasks(out1, "one")
            self.assertTrue(bool(blocking) or unreadable, (blocking, unreadable))
            self.assertTrue(any(b.get("state") == "task_pending" for b in blocking), blocking)

            (st / "jobs" / "one1.json").write_text(json.dumps({
                "id": "one1", "kind": "one", "demo": False, "status": "stopped",
                "operation": "pipeline", "operation_id": "op-one1", "output_dir": str(out1),
            }), encoding="utf-8")
            (out1 / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": False, "prompt": "legit clip", "seconds": 5,
                "aspect": "9:16", "output_dir": str(out1), "operation": "pipeline",
            }), encoding="utf-8")
            jm = jobs_mod.Jobs(root, st)
            self.addCleanup(jm.close)
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                jm.delete("one1", force=False)
            snap = jm.snapshot("one1", include_logs=False)
            self.assertTrue(snap["state_unreadable"])
            self.assertFalse(snap["can_resume_video"])
            self.assertEqual(
                jm._compute_recovery_action(
                    jm.records["one1"], {"can_resume_video": True}, None,
                    {"state": {"task": "rh-live-1", "cny": 0.15}}, {},
                ),
                ("retrieve_only", None),
            )

            # 2. Symlinked out/inputs in _compute_disk_summary must not leak external request.json title.
            out2 = root / "sym_inputs_out"
            out2.mkdir()
            os.symlink(ext_inputs, out2 / "inputs")
            rec2 = {
                "id": "one2", "kind": "one", "demo": False, "status": "paused",
                "operation": "pipeline", "output_dir": str(out2),
            }
            summary = jm._compute_disk_summary(rec2)
            self.assertNotIn("EXTERNAL SECRET TITLE", summary["title"])
            self.assertTrue(summary["state_unreadable"])

    # Value: protects=inputs.validate/needed_video_providers/resumable_comfyui_state reject symlinked or oversized state.json and segment-edit.json safely; fails_when=unbounded Path.read_text or direct out/inputs joins follow symlinks or exceed SAFE_JSON_MAX_BYTES; why_new=no prior test exercised inputs.validate on symlinked/oversized state.json or symlinked inputs in needed_video_providers; seam=none; no_claim=unit test with mocked/local filesystem paths only
    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_inputs_validate_and_providers_guard_symlinks_and_oversized_state(self):
        from h3ref import control
        from workbench import inputs as wb_inputs
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            # Build an external state.json with >9 frame refs to prove symlinked state.json is ignored by validate().
            many_refs = [str(outside / f"r{i}.png") for i in range(12)]
            (outside / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"character_reference_paths": many_refs}},
                "task": "ext-task-999",
                "provider": "comfyui",
                "comfyui_url": "http://127.0.0.1:8188",
            }), encoding="utf-8")

            out_dir = root / "job_out"
            out_dir.mkdir()
            os.symlink(outside / "state.json", out_dir / "state.json")

            script = _sample_film(root, shots=1)
            payload = {
                "kind": "film", "demo": False, "frames": "shot",
                "output_dir": str(out_dir), "film": script,
            }
            # Without safe_output_child, validate() reads symlinked state.json and raises too_many_references!
            validated = wb_inputs.validate(payload, root)
            self.assertEqual(validated["kind"], "film")

            # needed_video_providers and resumable_comfyui_state must ignore symlinked state.json / inputs/.
            one_job = {"kind": "one", "demo": False, "drain_only": True, "output_dir": str(out_dir), "operation": "pipeline"}
            self.assertEqual(wb_inputs.needed_video_providers(one_job, {"VIDEO_PROVIDER": "runninghub"}), [])
            self.assertEqual(wb_inputs.resumable_comfyui_state(one_job, {"VIDEO_PROVIDER": "runninghub"}), ([], False))

            # Symlinked inputs dir for segment-edit.json in needed_video_providers / resumable_comfyui_state.
            ext_in = outside / "seg_inputs"
            ext_in.mkdir()
            (ext_in / "segment-edit.json").write_text(json.dumps({"revision": "rev1", "applied": False}), encoding="utf-8")
            (ext_in / "segment-rev1").mkdir()
            (ext_in / "segment-rev1" / "state.json").write_text(json.dumps({
                "segs": {"0": {"task": "c-1", "provider": "comfyui", "comfyui_url": "http://127.0.0.1:8188"}}
            }), encoding="utf-8")
            seg_out = root / "seg_out"
            seg_out.mkdir()
            os.symlink(ext_in, seg_out / "inputs")
            seg_job = {"kind": "film", "demo": False, "drain_only": True, "output_dir": str(seg_out), "operation": "segment", "segment": 1}
            self.assertEqual(wb_inputs.needed_video_providers(seg_job, {"VIDEO_PROVIDER": "runninghub"}), [])
            self.assertEqual(wb_inputs.resumable_comfyui_state(seg_job, {"VIDEO_PROVIDER": "runninghub"}), ([], False))

            # Oversized regular state.json must not be read unboundedly by validate().
            big_out = root / "big_out"
            big_out.mkdir()
            (big_out / "state.json").write_text(json.dumps({"frames": {"s1-1": {"character_reference_paths": many_refs}}}), encoding="utf-8")
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 32):
                payload_big = {
                    "kind": "film", "demo": False, "frames": "shot",
                    "output_dir": str(big_out), "film": _sample_film(root, shots=1),
                }
                wb_inputs.validate(payload_big, root)

            # Symlinked output_dir (absolute, trailing slash, and relative intermediate symlink) must not read external state.json.
            sym_out = root / "sym_out_dir"
            os.symlink(outside, sym_out)
            for cand_dir in (str(sym_out), str(sym_out) + os.sep, "sym_out_dir"):
                payload_sym = {
                    "kind": "film", "demo": False, "frames": "shot",
                    "output_dir": cand_dir, "film": _sample_film(root, shots=1),
                }
                self.assertEqual(wb_inputs.validate(payload_sym, root)["kind"], "film")

            nested_ext = outside / "nested"
            nested_ext.mkdir()
            (nested_ext / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"character_reference_paths": many_refs}},
            }), encoding="utf-8")
            payload_nested = {
                "kind": "film", "demo": False, "frames": "shot",
                "output_dir": "sym_out_dir/nested", "film": _sample_film(root, shots=1),
            }
            self.assertEqual(wb_inputs.validate(payload_nested, root)["kind"], "film")

    # Value: protects=drain_only preflight in segments.py and inputs.py tolerates invalid non-key COMFYUI vars and malformed env COMFYUI_URL when saved URLs exist; fails_when=segments.preflight skips drain_video_env or inputs.preflight rejects malformed env COMFYUI_URL during mixed drain_only; why_new=existing drain tests covered single-saved-url happy path but not empty/needs_pool segment drain or mixed-pool malformed COMFYUI_URL; seam=none; no_claim=offline preflight validation only
    def test_drain_only_preflight_tolerates_invalid_comfy_preset_and_malformed_env_url(self):
        from workbench import inputs as wb_inputs, segments as seg_mod
        from workbench.i18n import InputError
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = _sample_film(root, shots=2)

            # 1. segments.preflight(drain_only=True) with in-flight ComfyUI task missing saved comfyui_url
            #    and broken COMFYUI_PRESET must pass via drain_video_env when COMFYUI_URL is valid.
            seg_out = root / "seg_drain"
            (seg_out / "inputs" / "segment-rev1").mkdir(parents=True)
            (seg_out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (seg_out / "state.json").write_text(json.dumps({"segs": {"0": {}}}), encoding="utf-8")
            (seg_out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "revision": "rev1", "segment": 1, "applied": False, "generated": False,
                "prompt_format": "h3", "previous": {},
            }), encoding="utf-8")
            (seg_out / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({
                "segs": {"0": {"task": "p-99", "provider": "comfyui"}}
            }), encoding="utf-8")
            seg_req = {
                "kind": "film", "demo": False, "frames": "none", "lang": "en",
                "output_dir": str(seg_out), "operation": "segment", "segment": 1,
                "drain_only": True, "film": script,
            }
            bad_preset_env = {
                "VIDEO_PROVIDER": "comfyui",
                "COMFYUI_URL": "http://127.0.0.1:8188",
                "COMFYUI_API_KEY": "test-key",
                "COMFYUI_PRESET": "broken_preset_value",
            }
            seg_mod.preflight(seg_req, bad_preset_env)

            # When COMFYUI_URL is malformed and no saved_url exists, drain_only reports missing COMFYUI_URL key (not invalid choice).
            bad_url_env = {
                "VIDEO_PROVIDER": "comfyui",
                "COMFYUI_URL": "not-a-valid-url",
                "COMFYUI_PRESET": "broken_preset_value",
            }
            with self.assertRaises(InputError) as cm:
                seg_mod.preflight(seg_req, bad_url_env)
            self.assertEqual(cm.exception.key, "keys")

            # 2. inputs.preflight(drain_only=True) with mixed saved_urls + needs_pool=True:
            #    valid env COMFYUI_URL + broken COMFYUI_PRESET passes via drain_video_env,
            #    while malformed env COMFYUI_URL still rejects with InputError because needs_pool requires a valid pool URL.
            mix_out = root / "mix_drain"
            (mix_out / "inputs").mkdir(parents=True)
            two_seg_script = _sample_film(root, shots=6)
            (mix_out / "inputs" / "film.json").write_text(json.dumps(two_seg_script), encoding="utf-8")
            (mix_out / "state.json").write_text(json.dumps({
                "segs": {
                    "0": {"task": "p-saved", "provider": "comfyui", "comfyui_url": "http://127.0.0.1:8188"},
                    "1": {"task": "p-nosaved", "provider": "comfyui"},
                }
            }), encoding="utf-8")
            mix_req = {
                "kind": "film", "demo": False, "frames": "none", "lang": "en",
                "output_dir": str(mix_out), "operation": "pipeline",
                "drain_only": True, "film": two_seg_script,
            }
            wb_inputs.preflight(mix_req, bad_preset_env)
            with self.assertRaises(InputError):
                wb_inputs.preflight(mix_req, bad_url_env)

    # Value: protects=Flask @app.errorhandler routes for DeleteIOError and ControlWriteError return 500 RFC 9457 application/problem+json with side_effects and correlation instance; fails_when=error handlers regress status, media type, code, or side_effects propagation; why_new=existing tests called Jobs.delete/pause directly without Flask HTTP errorhandler round-trip; seam=none; no_claim=Flask test_client mock injection only
    def test_http_delete_io_and_control_write_errors_return_rfc9457(self):
        from h3ref import control
        from workbench import jobs as jobs_mod
        from workbench.server import create_app
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = root / "st"
            (st / "jobs").mkdir(parents=True)
            out_dir = root / "out"
            (out_dir / "inputs").mkdir(parents=True)
            (st / "jobs" / "err1.json").write_text(json.dumps({
                "id": "err1", "kind": "one", "demo": True, "status": "paused",
                "operation": "pipeline", "operation_id": "op-err1", "output_dir": str(out_dir),
            }), encoding="utf-8")
            app = create_app(storage=st, env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            hdr = {"X-Workbench": "1"}

            # 1. DeleteIOError -> 500 application/problem+json with side_effects='none' and 'partial'
            for se in ("none", "partial"):
                with mock.patch.object(
                    jobs_mod.Jobs, "delete",
                    side_effect=jobs_mod.DeleteIOError(str(st / "jobs" / "err1.json"), "EACCES", side_effects=se),
                ):
                    resp = client.delete("/api/jobs/err1", headers=hdr)
                self.assertEqual(resp.status_code, 500)
                self.assertIn("application/problem+json", resp.content_type)
                body = resp.get_json()
                self.assertEqual(body["code"], "job_delete_io_error")
                self.assertEqual(body["recovery"]["side_effects"], se)
                self.assertTrue(body.get("instance"))

            # 2. ControlWriteError on /pause and /stop -> 500 application/problem+json
            for endpoint in ("/api/jobs/err1/pause", "/api/jobs/err1/stop"):
                target_method = "pause" if endpoint.endswith("/pause") else "stop"
                with mock.patch.object(
                    jobs_mod.Jobs, target_method,
                    side_effect=jobs_mod.ControlWriteError("disk full"),
                ):
                    resp = client.post(endpoint, headers=hdr, json={})
                self.assertEqual(resp.status_code, 500)
                self.assertIn("application/problem+json", resp.content_type)
                body = resp.get_json()
                self.assertEqual(body["code"], "job_control_write_failed")
                self.assertEqual(body["recovery"]["side_effects"], "none")
                self.assertTrue(body.get("instance"))


class Step11Batch1SafetyRegressionsTest(unittest.TestCase):
    """Regressions for Step 11 P0 safety, pause, stop-grace, and delete guards."""

    # Value: protects=POSIX _terminate_verified_orphan and Jobs.__init__ startup stop recovery against signaling unverified PIDs when current identity is unreadable; fails_when=_pid_reused returns False on None/inaccessible identity and killpg fires; why_new=prior PID reuse test only tested explicit mismatch (OLD!=NEW), not unreadable current identity; seam=none; no_claim=real OS PID reuse race
    @unittest.skipIf(os.name == "nt", "POSIX orphan killpg guard")
    def test_terminate_verified_orphan_and_startup_fail_closed_when_pid_identity_unreadable(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "orphan_unreadable"
            (out / "inputs").mkdir(parents=True)

            # 1. Direct _terminate_verified_orphan with live PID, unreadable current identity, unlocked worker.lock:
            #    must raise PermissionError and NEVER call os.killpg or os.kill.
            with mock.patch.object(jobs_mod, "process_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "capture_process_identity", return_value=None), \
                 mock.patch.object(jobs_mod, "probe_worker_lock", return_value="unlocked"), \
                 mock.patch.object(os, "killpg") as m_killpg, \
                 mock.patch.object(os, "kill") as m_kill:
                with self.assertRaises(PermissionError):
                    jobs_mod._terminate_verified_orphan(88888, "posix:OLD_START_TIME", out)
            m_killpg.assert_not_called()
            m_kill.assert_not_called()

            # 2. Startup recovery for status='stopping' with unreadable current identity must NOT spawn orphan killpg.
            st = root / "st_unreadable"
            (st / "jobs").mkdir(parents=True)
            (st / "jobs" / "unrstop.json").write_text(json.dumps({
                "id": "unrstop", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "stopping", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-us1",
                "pid": 88888, "pid_identity": "posix:OLD_START_TIME",
            }), encoding="utf-8")
            with mock.patch.object(jobs_mod, "worker_locked", return_value=False), \
                 mock.patch.object(jobs_mod, "probe_worker_lock", return_value="unlocked"), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "capture_process_identity", return_value=None), \
                 mock.patch.object(jobs_mod, "_terminate_verified_orphan") as m_term:
                runner = jobs_mod.Jobs(root, st)
                self.addCleanup(runner.close)
                self.assertEqual(runner.records["unrstop"]["status"], "interrupted")
                self.assertTrue(runner.records["unrstop"].get("stop_requested"))
            m_term.assert_not_called()

    # Value: protects=film._run_locked and Jobs._sync_completed_outputs_on_zero_exit against swallowing JobPaused when frame_failures and drain_only/pause coincide; fails_when=except control.JobPaused: pass returns job.dir (exit 0) and settles pausing/drain_only job as succeeded; why_new=prior drain_only frame tests had missing PNGs (stage_frames raised before line 1734), never existing PNG + error; seam=none; no_claim=live video provider calls
    def test_drain_only_and_pausing_with_frame_failures_raises_job_paused_not_succeeded(self):
        from h3ref import control, film
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "drain_fail_pause"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            script = _sample_film(root, shots=2)
            film_path = out / "inputs" / "film.json"
            film_path.write_text(json.dumps(script), encoding="utf-8")
            # Both prior frame PNGs exist on disk so stage_frames 'incomplete' is empty,
            # while s1-1 carries an error and seg 0 has an in-flight video task.
            (out / "frames" / "s1-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out / "frames" / "s1-2.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            job_obj = film.Job(out)
            job_obj.put("frames", "s1-1", error="moderation rejected")
            job_obj.put("segs", "0", task="rh-seg-inflight", provider="runninghub")

            with mock.patch.object(film, "stage_generate", side_effect=control.JobPaused()):
                with self.assertRaises(control.JobPaused):
                    film.run(out, film_path, "shot", drain_only=True, should_pause=lambda: True)

            # Defense-in-depth: _sync_completed_outputs_on_zero_exit must return 'paused' (not 'succeeded')
            # when record is 'pausing' or request has drain_only=True with unresolved frame_failures.
            job_obj.state["frame_failures"] = ["s1-1"]
            job_obj.save()
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            req_pipe = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "drain_only": True, "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req_pipe), encoding="utf-8")
            rec_pipe = {
                "id": "dfp1", "kind": "film", "demo": False, "output_dir": str(out),
                "status": "pausing", "operation": "pipeline", "operation_id": "op-dfp1", "lang": "en",
            }
            settled = runner._sync_completed_outputs_on_zero_exit(req_pipe, rec_pipe, "en", best_effort=False)
            self.assertEqual(settled, "paused")
            self.assertEqual(rec_pipe["operation"], "pipeline")

    # Value: protects=_bg_stop submission_unknown backend grace window from being shortened by HTTP wait_seconds; fails_when=short wait_seconds (e.g. 0.1s or default 1.5s) kills worker before provider task_id persists; why_new=prior grace tests used wait_seconds=3.0 where wait_seconds-0.5 happened to exceed task_id latency; seam=none; no_claim=real provider network latency
    def test_stop_submission_unknown_grace_independent_of_wait_seconds(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            out = root / "grace_decoupled"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(
                json.dumps({"submission_unknown": True, "provider": "runninghub"}), encoding="utf-8"
            )
            rec = {
                "id": "gdec1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-gdec1", "pid": 46461,
            }
            runner.records["gdec1"] = rec
            runner.save(rec)
            rs = jobs_mod.RunState("op-gdec1")
            runner._run_states["gdec1"] = rs
            child = mock.Mock(pid=46461)
            child.poll.return_value = None
            runner.children["gdec1"] = child

            t_start = time.monotonic()
            done_evt = threading.Event()
            saw_task = {"ok": False}

            def _delayed_task_id(_d, _k):
                # Task ID persists at 0.85s (> old 0.5s grace for wait_seconds=0.1, < decoupled 2.5s grace).
                if time.monotonic() - t_start >= 0.85:
                    (out / "state.json").write_text(
                        json.dumps({"task": "rh-decoupled-77", "submission_unknown": False, "provider": "runninghub"}),
                        encoding="utf-8",
                    )
                    return [{"kind": "clip", "state": "task_pending", "task_id": "rh-decoupled-77"}], False
                return [{"kind": "clip", "state": "submission_unknown", "task_id": None}], False

            def _stop_child(_ch):
                st_doc = json.loads((out / "state.json").read_text(encoding="utf-8"))
                saw_task["ok"] = (st_doc.get("task") == "rh-decoupled-77" and not st_doc.get("submission_unknown"))
                with runner.lock:
                    rec.update(status="stopped", error=None)
                    runner.children.pop("gdec1", None)
                    rs.outcome = jobs_mod.RunOutcome("gdec1", "stopped", "op-gdec1", has_unsettled_tasks=True, has_submission_unknown=False)
                    rs.event.set()
                done_evt.set()

            with mock.patch.object(jobs_mod, "unsettled_tasks", side_effect=_delayed_task_id), \
                 mock.patch.object(jobs_mod, "stop_child", side_effect=_stop_child):
                # Short HTTP wait_seconds=0.1 returns 202 promptly while backend still waits for task_id.
                code, _ = runner.stop("gdec1", operation_id="op-gdec1", wait_seconds=0.1)
                self.assertEqual(code, 202)
                self.assertTrue(done_evt.wait(timeout=3.5), "_bg_stop did not finish in time")
            self.assertTrue(saw_task["ok"], "stop_child killed worker before 0.85s provider response under wait_seconds=0.1")

    # Value: protects=Jobs.delete against non-force deletion of legacy non-demo records missing has_unsettled_tasks/state_unreadable when output mountpoint is an empty existing directory; fails_when=out_is_dir branch skips missing-state guard because legacy record omits both fields; why_new=prior legacy delete test used missing output_dir (out_is_dir=False), not existing empty mountpoint; seam=none; no_claim=real OS unmount events
    def test_delete_blocks_legacy_record_without_unsettled_fields_on_empty_mountpoint(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            empty_mount = root / "empty_mountpoint"
            empty_mount.mkdir()
            rec = {
                "id": "legmp1", "kind": "film", "demo": False, "output_dir": str(empty_mount),
                "created_at": "2026-10-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-legmp1",
                # Intentionally omit has_unsettled_tasks and state_unreadable (pre-PR1 legacy record).
            }
            runner.records["legmp1"] = rec
            runner.save(rec)
            with self.assertRaises(jobs_mod.DeleteBlockedError) as ctx:
                runner.delete("legmp1", force=False)
            self.assertTrue(ctx.exception.state_unreadable)
            self.assertTrue(any(item.get("state") == "state_missing" for item in ctx.exception.blocking_items))
            self.assertIn("legmp1", runner.records)
            res = runner.delete("legmp1", force=True, acknowledge_unsettled=True)
            self.assertEqual(res, {"deleted": True, "id": "legmp1"})


class Step11Batch2StateLockPrefillRegressionsTest(unittest.TestCase):
    """Regressions for Step 11 P1 state.json size, resume lock race, and prefill ancestor symlink."""

    # Value: protects=large valid >10 MiB film state.json remaining readable/resumable (including retrieve_only) and Jobs.create rejecting pathological films whose projected state.json exceeds SAFE_STATE_JSON_MAX_BYTES; fails_when=10 MiB SAFE_JSON_MAX_BYTES marks legitimate 11.5 MiB state.json state_unreadable and locks out paid retrieve_only; why_new=prior oversized tests only tested truncated >10 MiB junk files, never legitimate >10 MiB multi-shot state.json; seam=none; no_claim=live provider calls
    def test_large_valid_state_json_over_10mib_readable_and_pathological_film_rejected_at_create(self):
        from h3ref import control
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            out = root / "big_valid_film"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "clips").mkdir()
            script = _sample_film(root, shots=2)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "frames" / "s1-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (out / "frames" / "s1-2.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "pipeline", "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            # Build a valid ~11.2 MiB state.json (> 10 MiB SAFE_JSON_MAX_BYTES) with an in-flight paid segment task.
            big_text = "风格描述" * (1_000_000)  # ~12 MB UTF-8
            state_doc = {
                "frames": {"s1-1": {"prompt": big_text[:4_000_000], "cny": 0.1}, "s1-2": {"prompt": big_text[:4_000_000], "cny": 0.1}},
                "segs": {"0": {"zh": big_text[:3_600_000], "task": "rh-big-1", "provider": "runninghub", "submitted": 1700000000.0}},
            }
            state_bytes = json.dumps(state_doc, ensure_ascii=False).encode("utf-8")
            self.assertGreater(len(state_bytes), control.SAFE_JSON_MAX_BYTES)
            (out / "state.json").write_bytes(state_bytes)

            rec = {
                "id": "bigf1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-bigf1",
            }
            runner.records["bigf1"] = rec
            runner.save(rec)

            snap = runner.snapshot("bigf1", include_logs=False)
            self.assertFalse(snap.get("state_unreadable"), "valid ~11.5 MiB state.json was marked state_unreadable")
            self.assertTrue(snap.get("has_unsettled_tasks"))
            self.assertEqual(snap.get("recovery_action"), "retrieve_only")

            with mock.patch.object(jobs_mod, "preflight"), mock.patch.object(runner, "launch"):
                resumed = runner.resume("bigf1", {"RUNNINGHUB_API_KEY": "test-key"}, intent="retrieve_only")
            self.assertEqual(resumed["id"], "bigf1")

            # Pathological film request whose projected state.json exceeds SAFE_STATE_JSON_MAX_BYTES is rejected at create
            # for real schema fields 'look' and 'speech' (as well as legacy 'style').
            huge_text = "A" * (600 * 1024)  # 600 KiB * 40 shots * ~5x expansion > 64 MiB
            pathological_shots = [
                {"start": i * 6.0, "end": (i + 1) * 6.0, "action": f"shot {i}", "camera": "wide"}
                for i in range(40)
            ]
            for field_name in ("look", "speech"):
                pathological_film = {
                    "title": f"too-big-{field_name}", "aspect": "16:9", field_name: huge_text,
                    "setting": "room", "cast": [], "shots": pathological_shots,
                }
                proj_dir = root / f"huge_proj_{field_name}"
                with mock.patch.object(jobs_mod, "preflight"), mock.patch.object(runner, "launch"):
                    with self.assertRaises(jobs_mod.InputError):
                        runner.create(
                            {"kind": "film", "demo": True, "output_dir": str(proj_dir), "frames": "shot", "film": pathological_film},
                            {"H3_SKIP_PREFLIGHT": "1"},
                            "en",
                        )
                self.assertFalse(proj_dir.exists())

    # Value: protects=POSIX worker.lock exclusivity across resume() state reconciliation AND Jobs.run() post-exit settlement; fails_when=resume reconciles state.json before holding worker.lock or Jobs.run drops lock before _sync_completed_outputs_on_zero_exit; why_new=prior worker.lock tests only checked lock while child subprocess was running, not during resume reconciliation or parent settlement; seam=none; no_claim=Windows locking semantics (POSIX-only)
    @unittest.skipIf(os.name == "nt", "POSIX worker.lock test")
    def test_resume_holds_posix_worker_lock_during_reconcile_and_settlement(self):
        from h3ref import film
        from workbench import jobs as jobs_mod, segments as seg_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            out = root / "lock_resume_job"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "clips").mkdir()
            script = _sample_film(root, shots=4)
            for idx, sh in enumerate(script["shots"]):
                sh["start"] = idx * 6.0
                sh["end"] = (idx + 1) * 6.0
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            for s_obj in film.plan(script["shots"]):
                for p_obj in film.refs(script, s_obj, "shot"):
                    if p_obj["kind"] == "frame":
                        (out / "frames" / f"s{s_obj['idx'] + 1}-{p_obj['shot'] + 1}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            clip1 = out / "clips" / "seg1.mp4"
            clip1.write_bytes(b"fake-mp4")
            (out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {"0": {"file": str(clip1), "cny": 0.1}},
            }), encoding="utf-8")
            (out / "inputs" / "segment-rev1").mkdir()
            (out / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({"segs": {"0": {"terminal_failed": True, "error": "boom"}}}), encoding="utf-8")
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev1", "applied": False, "generated": False, "publishing": False, "version": None,
            }), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "segment", "segment": 1, "segment_revision": "rev1", "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            rec = {
                "id": "lkr1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "failed", "error": "boom",
                "lang": "en", "operation": "segment", "operation_id": "op-lkr1",
            }
            runner.records["lkr1"] = rec
            runner.save(rec)
            rev_ver = runner.snapshot("lkr1", include_logs=False)["review"]["version"]
            (out / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": rev_ver, "dirty_segments": []}), encoding="utf-8")

            observed = {"reconcile_lock": None, "cli_blocked_in_reconcile": False, "settle_lock": None}
            orig_reconcile = seg_mod.reconcile_pending_segment

            def _spy_reconcile(*a, **kw):
                observed["reconcile_lock"] = jobs_mod.probe_worker_lock(out)
                try:
                    with film.hold_posix_worker_lock(out):
                        pass
                except RuntimeError:
                    observed["cli_blocked_in_reconcile"] = True
                return orig_reconcile(*a, **kw)

            orig_sync = runner._sync_completed_outputs_on_zero_exit

            def _spy_sync(*a, **kw):
                observed["settle_lock"] = jobs_mod.probe_worker_lock(out)
                return orig_sync(*a, **kw)

            class _QuickChild:
                def __init__(self, *a, **kw):
                    self.pid = 54321
                    self.stdout = iter([])
                    self._rc = 0
                def poll(self):
                    return self._rc
                def wait(self, timeout=None):
                    return self._rc

            with mock.patch.object(jobs_mod, "preflight"), \
                 mock.patch.object(seg_mod, "reconcile_pending_segment", side_effect=_spy_reconcile), \
                 mock.patch.object(runner, "_sync_completed_outputs_on_zero_exit", side_effect=_spy_sync), \
                 mock.patch.object(jobs_mod.subprocess, "Popen", side_effect=_QuickChild), \
                 mock.patch.object(jobs_mod, "stop_posix_descendants_on_exit"):
                runner.resume("lkr1", {})
                rs = runner._run_states.get("lkr1")
                if rs is not None:
                    self.assertTrue(rs.event.wait(timeout=5.0))
                else:
                    # Wait briefly if thread already settled and popped _run_states.
                    deadline = time.monotonic() + 5.0
                    while runner.records["lkr1"]["status"] in jobs_mod.ACTIVE_STATUSES and time.monotonic() < deadline:
                        time.sleep(0.02)

            self.assertEqual(observed["reconcile_lock"], "held", "worker.lock was not held during resume reconciliation")
            self.assertTrue(observed["cli_blocked_in_reconcile"], "direct CLI could acquire worker.lock during resume reconciliation")
            self.assertEqual(observed["settle_lock"], "held", "worker.lock was released before _sync_completed_outputs_on_zero_exit")
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked", "worker.lock leaked after job settled")

    # Value: protects=control.safe_inputs_child/safe_output_child and GET /api/jobs/<id>/prefill against symlinked ancestor directory redirection; fails_when=replacing a writable parent directory above output_dir with a symlink redirects /prefill to read another directory's request.json; why_new=prior symlink tests only replaced job dir, inputs/, or leaf files, never an ancestor directory above output_dir; seam=none; no_claim=Windows NTFS junctions (POSIX symlink test)
    @unittest.skipIf(os.name == "nt", "POSIX ancestor symlink test")
    def test_prefill_and_safe_inputs_child_reject_symlinked_ancestor_directory(self):
        import shutil
        from h3ref import control
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            st = root / "storage"
            (st / "jobs").mkdir(parents=True)

            # Original registered directory under shared_parent/job1
            shared_parent = root / "shared_parent"
            orig_job = shared_parent / "job1"
            (orig_job / "inputs").mkdir(parents=True)
            (orig_job / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": True, "prompt": "ORIGINAL_PROMPT", "seconds": 5, "aspect": "16:9", "images": []}),
                encoding="utf-8",
            )

            # Victim directory outside registered output path
            victim_parent = root / "victim_parent"
            (victim_parent / "job1" / "inputs").mkdir(parents=True)
            (victim_parent / "job1" / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": True, "prompt": "SECRET_OTHER_TENANT", "seconds": 5, "aspect": "16:9", "images": []}),
                encoding="utf-8",
            )
            (victim_parent / "job1" / "state.json").write_text(json.dumps({"task": "secret"}), encoding="utf-8")

            (st / "jobs" / "anc1.json").write_text(json.dumps({
                "id": "anc1", "kind": "one", "demo": True, "output_dir": str(orig_job),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-anc1",
            }), encoding="utf-8")

            # Replace writable ancestor shared_parent with symlink -> victim_parent.
            shutil.rmtree(shared_parent)
            os.symlink(victim_parent, shared_parent)

            self.assertIsNone(control.safe_inputs_child(orig_job, "request.json"))
            self.assertIsNone(control.safe_output_child(orig_job, "state.json"))

            app = create_app(storage=st, env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            resp = client.get("/api/jobs/anc1/prefill", headers={"Accept-Language": "en"})
            self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
            self.assertNotIn("SECRET_OTHER_TENANT", resp.get_data(as_text=True))
            self.assertEqual(resp.get_json()["code"], "job_prefill_corrupt")


class Step11Batch3StateMachineRedactionDowngradeRegressionsTest(unittest.TestCase):
    """Regressions for Step 11 segment retrieve_only mismatch, >4KB log redaction, /stop 202 polling, and prepare_downgrade."""

    # Value: protects=_compute_recovery_action from advertising retrieve_only on op='segment' with submission_unknown and an inflight sibling segment; fails_when=unroutable_seg_op omits op='segment' so snapshot enables Retrieve while /resume rejects with HTTP 400; why_new=prior unroutable_seg_op tests only covered assemble/rewrite_segment/rewrite_prompts, never op='segment'; seam=none; no_claim=live UI clicks
    def test_segment_op_with_submission_unknown_and_inflight_sibling_returns_jump_blocker(self):
        from h3ref import film
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            out = root / "seg_unknown_sib"
            (out / "inputs" / "segment-revu1").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "clips").mkdir()
            script = _sample_film(root, shots=4)
            for idx, sh in enumerate(script["shots"]):
                sh["start"] = idx * 6.0
                sh["end"] = (idx + 1) * 6.0
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            for s_obj in film.plan(script["shots"]):
                for p_obj in film.refs(script, s_obj, "shot"):
                    if p_obj["kind"] == "frame":
                        (out / "frames" / f"s{s_obj['idx'] + 1}-{p_obj['shot'] + 1}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            from workbench import segments as seg_mod
            clip1 = out / "clips" / "seg1.mp4"
            clip1.write_bytes(b"mp4-seg1")
            clip1_ver = seg_mod.clip_version(clip1, out)
            (out / "state.json").write_text(json.dumps({
                "frames": {},
                "segs": {
                    "0": {"file": str(clip1), "cny": 0.1},
                    "1": {"task": "rh-sib-inflight", "provider": "runninghub", "submitted": 1700000000.0},
                },
            }), encoding="utf-8")
            (out / "inputs" / "segment-revu1" / "state.json").write_text(json.dumps({
                "segs": {"0": {"submission_unknown": True, "provider": "runninghub"}},
            }), encoding="utf-8")
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "revu1", "applied": False, "generated": False, "publishing": False,
                "version": clip1_ver, "previous": {"file": str(clip1), "cny": 0.1},
            }), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                "frames": "shot", "operation": "segment", "segment": 1, "segment_revision": "revu1", "film": script,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            rec = {
                "id": "segu1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-segu1",
            }
            runner.records["segu1"] = rec
            runner.save(rec)

            snap = runner.snapshot("segu1", include_logs=False)
            self.assertEqual(snap["recovery_action"], "jump_blocker")
            self.assertEqual(snap["blocking_target"], {"kind": "segment", "key_or_number": 1})
            with self.assertRaises(jobs_mod.InputError):
                runner.resume("segu1", {"RUNNINGHUB_API_KEY": "test-key"}, intent="retrieve_only")

    # Value: protects=Jobs.read_log_chunk against splitting secret-redaction boundaries when an unaligned offset falls >4096 bytes into a single log line; fails_when=4096-byte lookback clamps mid-key-prefix so RUNNINGHUB_API_KEY=... regex fails and leaks suffix; why_new=prior log realignment tests only tested <100 byte lines; seam=none; no_claim=streaming multi-MB log lines
    def test_read_log_chunk_unaligned_offset_inside_over_4kb_line_redacts_secret(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "st")
            self.addCleanup(runner.close)
            out = root / "log_over4k"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "log4k", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-log4k",
            }
            runner.records["log4k"] = rec
            runner.save(rec)
            # At offset=4098, old 4096-byte lookback clamped line_start=2 (cutting off bytes 0..1 of the secret
            # while secret_tail starts at byte 4100 > offset), causing self.redact() to miss and leak secret_tail!
            secret_tail = "LEAKED_TAIL_987654321"
            long_val = ("X" * 4100) + secret_tail
            runner.remember_secrets({"RUNNINGHUB_API_KEY": long_val})
            line_bytes = f"{long_val}\nnext line\n".encode("utf-8")
            (runner.storage / "jobs" / "log4k.log").write_bytes(line_bytes)

            res = runner.read_log_chunk("log4k", offset=4098, limit=16384)
            self.assertNotIn(secret_tail, res["chunk"], "secret tail leaked across 4096-byte lookback boundary")
            self.assertIn("next line", res["chunk"])

            # Also verify that when the true enclosing line exceeds limit, unaligned offset emits truncation marker.
            res_small = runner.read_log_chunk("log4k", offset=4098, limit=1024)
            self.assertNotIn(secret_tail, res_small["chunk"])
            self.assertIn("[line truncated:", res_small["chunk"])

    # Value: protects=GET /api/jobs/<id> poll_url contract after restart-recovery /stop returns 202 on interrupted+stop_requested; fails_when=snapshot never transitions interrupted+stop_requested to stopped after orphan worker exits; why_new=prior restart-recovery test only re-called POST /stop, never polled GET poll_url; seam=none; no_claim=real OS orphan exit timing
    def test_restart_recovery_stop_202_poll_url_transitions_to_stopped_when_orphan_exits(self):
        from workbench import jobs as jobs_mod
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = root / "st"
            (st / "jobs").mkdir(parents=True)
            out = root / "rr_poll"
            (out / "inputs").mkdir(parents=True)
            (st / "jobs" / "rrp1.json").write_text(json.dumps({
                "id": "rrp1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "interrupted", "error": "interrupted",
                "lang": "en", "operation": "pipeline", "operation_id": "op-rrp1",
                "stop_requested": True, "pid": 77711,
            }), encoding="utf-8")
            app = create_app(storage=st, env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

            alive = {"v": True}
            with mock.patch.object(runner, "_record_owns_live_process", side_effect=lambda *_a, **_kw: (alive["v"], 77711 if alive["v"] else None)):
                r_stop = client.post("/api/jobs/rrp1/stop", json={"operation_id": "op-rrp1"}, headers=headers)
                self.assertEqual(r_stop.status_code, 202)
                poll_url = r_stop.get_json()["poll_url"]
                self.assertEqual(poll_url, "/api/jobs/rrp1")

                # Orphan exits; polling GET poll_url must settle the record to status='stopped'.
                alive["v"] = False
                r_poll = client.get(poll_url, headers={"Accept-Language": "en"})
                self.assertEqual(r_poll.status_code, 200)
                body = r_poll.get_json()
                self.assertEqual(body["status"], "stopped")
                self.assertIsNone(body.get("error"))
                self.assertFalse(body.get("stop_requested"))
                self.assertEqual(runner.records["rrp1"]["status"], "stopped")

    # Value: protects=scripts/prepare_downgrade.py against failing open when inputs/frame-edit.json or segment-edit.json vanished on non-demo film job with has_unsettled_tasks=True; fails_when=downgrade only checks state.json.exists() and converts record to interrupted; why_new=prior downgrade tests only deleted state.json, never inputs/frame-edit.json or inputs/segment-edit.json; seam=none; no_claim=multi-process filesystem races
    def test_prepare_downgrade_blocks_missing_frame_and_segment_edit_when_has_unsettled_tasks(self):
        import scripts.prepare_downgrade as dg_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for idx, (op_name, expected_file) in enumerate((("frame", "frame-edit.json"), ("segment", "segment-edit.json")), start=1):
                wb = root / f"wb_{op_name}"
                (wb / "jobs").mkdir(parents=True)
                out = root / f"out_{op_name}"
                (out / "inputs").mkdir(parents=True)
                (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                # Intentionally omit inputs/frame-edit.json or inputs/segment-edit.json!
                (wb / "jobs" / f"dg{idx}.json").write_text(json.dumps({
                    "id": f"dg{idx}", "kind": "film", "demo": False, "output_dir": str(out),
                    "status": "paused", "operation": op_name, "has_unsettled_tasks": True, "state_unreadable": False,
                }), encoding="utf-8")
                converted, ids, blockers = dg_mod.prepare_downgrade(wb, dry_run=True)
                self.assertEqual(converted, 0, f"expected downgrade blocked for missing {expected_file}")
                self.assertEqual(ids, [])
                self.assertTrue(any(expected_file in b for b in blockers), blockers)

    # Value: protects=symlink ancestor confinement across artifact serving, Jobs.artifacts, unsettled_tasks, summaries, prepare_downgrade, and control.json write/unlink; fails_when=swapping an output_dir ancestor to a symlink allows reading victim files or writing/unlinking inputs/control.json in victim; why_new=prior tests only symlinked output_dir itself or inputs/, never an ancestor directory above output_dir; seam=none; no_claim=NTFS junction creation on Windows (POSIX symlink test)
    @unittest.skipIf(os.name == "nt", "requires POSIX symlinks")
    def test_symlink_ancestor_rejected_by_artifacts_control_and_scans(self):
        from h3ref import control
        import scripts.prepare_downgrade as dg_mod
        from workbench import jobs as jobs_mod, segments as seg_mod
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim"
            (victim / "job" / "inputs").mkdir(parents=True)
            (victim / "job" / "report.md").write_text("VICTIM_SECRET_REPORT", encoding="utf-8")
            (victim / "job" / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            victim_ctrl = victim / "job" / "inputs" / "control.json"
            victim_ctrl.write_text('{"action":"keep"}', encoding="utf-8")

            link_parent = root / "link_parent"
            os.symlink(victim, link_parent)
            aliased_out = link_parent / "job"

            # 1. Artifact resolution & files HTTP route reject symlinked ancestor.
            self.assertIsNone(seg_mod.is_safe_output_artifact_path(aliased_out, "report.md"))
            app = create_app(storage=root / "wb", env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            rec = {
                "id": "anc1", "kind": "film", "demo": False, "output_dir": str(aliased_out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline",
            }
            runner.records["anc1"] = rec
            runner.save(rec)
            ctx = {"pending": {}, "state_unreadable": False}
            self.assertEqual(runner.artifacts(rec, ctx), [])
            self.assertTrue(ctx["state_unreadable"])
            resp = app.test_client().get("/api/jobs/anc1/files/report.md")
            self.assertEqual(resp.status_code, 404)

            # 2. unsettled_tasks, disk summary, and prepare_downgrade mark ancestor symlink unreadable.
            self.assertEqual(jobs_mod.unsettled_tasks(aliased_out, "film"), ([], True))
            self.assertEqual(dg_mod._find_errorless_pending_frames(aliased_out), ([], True))
            snap = runner.snapshot("anc1", include_logs=False)
            self.assertTrue(snap["state_unreadable"])
            self.assertEqual(snap["report"], "")

            # 3. control.write_control_file raises OSError and unlink_control_file leaves victim control.json intact.
            with self.assertRaises(OSError):
                control.write_control_file(aliased_out, {"action": "pause", "operation_id": "op1"})
            control.unlink_control_file(aliased_out)
            self.assertTrue(victim_ctrl.is_file())
            self.assertEqual(victim_ctrl.read_text(encoding="utf-8"), '{"action":"keep"}')

    # Value: protects=Jobs._snapshot 100 KB tail log redaction against mid-token secret splits and single oversized lines; fails_when=a registered secret spanning file_size - 100000 leaks its unredacted suffix via snapshot()['logs']; why_new=existing redaction tests only checked read_log_chunk, not Jobs._snapshot include_logs=True; seam=none; no_claim=multi-line secrets
    def test_snapshot_redacts_secret_across_100kb_and_truncates_oversized_tail_line(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "wb")
            self.addCleanup(runner.close)
            out = root / "out_snap_log"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "slog1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline",
            }
            runner.records["slog1"] = rec
            runner.save(rec)
            tok = "DUMMY_VAL_SPLIT_BOUNDARY_SUFFIX_MARKER"
            runner.remember_secrets({"LLM_API_KEY": tok})

            # Case 1: secret spans file_size - 100000 across a normal line followed by complete tail lines.
            tail_lines = ("normal log line\n" * 6249)  # 99,984 bytes
            prefix_pad = "x" * 1000 + "\n"
            crossing = f"auth={tok}\n"
            # Place the middle of `tok` right across file_size - 100000.
            payload = (prefix_pad + crossing + tail_lines).encode("utf-8")
            self.assertGreater(len(payload), 100000)
            log_file = runner.storage / "jobs" / "slog1.log"
            log_file.write_bytes(payload)
            logs_1 = runner.snapshot("slog1", include_logs=True)["logs"]
            self.assertNotIn("SUFFIX_MARKER", logs_1)
            self.assertNotIn(tok, logs_1)
            self.assertIn("normal log line", logs_1)

            # Case 2: single >100 KB line with no newline and secret at the tail must emit truncation marker, no leak.
            single_huge = ("Z" * 100020 + tok).encode("utf-8")
            log_file.write_bytes(single_huge)
            logs_2 = runner.snapshot("slog1", include_logs=True)["logs"]
            self.assertNotIn("SUFFIX_MARKER", logs_2)
            self.assertNotIn(tok, logs_2)
            self.assertIn("[line truncated:", logs_2)

    # Value: protects=POSIX Jobs.resume error precedence when worker.lock is held by an active job; fails_when=stale operation_id returns 400 alive instead of 409 job_operation_mismatch or active status returns 400 alive instead of 400 resume; why_new=prior POSIX worker.lock resume tests only targeted paused jobs with matching op_id; seam=none; no_claim=Windows locking (POSIX-only)
    @unittest.skipIf(os.name == "nt", "requires POSIX fcntl.flock")
    def test_posix_resume_running_stale_op_returns_409_and_active_returns_resume_not_alive(self):
        import fcntl
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = create_app(storage=root / "wb", env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            out = root / "run_lock_job"
            (out / "inputs").mkdir(parents=True)
            rec = {
                "id": "rlock1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "running", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-live", "pid": os.getpid(),
            }
            runner.records["rlock1"] = rec
            runner.save(rec)
            lock_path = out / "inputs" / "worker.lock"
            lock_f = open(lock_path, "wb")
            self.addCleanup(lock_f.close)
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            client = app.test_client()
            hdrs = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            r_stale = client.post("/api/jobs/rlock1/resume", json={"operation_id": "op-OLD"}, headers=hdrs)
            self.assertEqual(r_stale.status_code, 409)
            self.assertEqual(r_stale.get_json()["code"], "job_operation_mismatch")

            r_active = client.post("/api/jobs/rlock1/resume", json={}, headers=hdrs)
            self.assertEqual(r_active.status_code, 400)
            self.assertEqual(r_active.get_json().get("code"), "resume")

    # Value: protects=Jobs._snapshot fail-closed state_unreadable handling when output_dir/inputs is a symlink containing segment-edit.json; fails_when=current_stamp bypasses safe_inputs_child and causes HTTP 400 segment_snapshot_changed instead of state_unreadable=True; why_new=prior symlinked inputs tests did not seed segment-edit.json while calling snapshot(); seam=none; no_claim=NTFS junctions on Windows (POSIX symlink test)
    @unittest.skipIf(os.name == "nt", "requires POSIX symlinks")
    def test_snapshot_symlinked_inputs_returns_state_unreadable_not_400(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "wb")
            self.addCleanup(runner.close)
            out = root / "sym_inputs_job"
            real_inputs = root / "real_inputs"
            real_inputs.mkdir(parents=True)
            (real_inputs / "segment-edit.json").write_text(json.dumps({"number": 1, "revision": "r1"}), encoding="utf-8")
            out.mkdir()
            os.symlink(real_inputs, out / "inputs")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "symin1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline",
            }
            runner.records["symin1"] = rec
            runner.save(rec)
            snap = runner.snapshot("symin1", include_logs=False)
            self.assertTrue(snap["state_unreadable"])

    # Value: protects=POSIX _terminate_verified_orphan fail-closed behavior whenever inputs/worker.lock is held or unreadable; fails_when=PID reuse, ProcessLookupError, or unreadable lock causes _terminate_verified_orphan to return None instead of raising TimeoutError; why_new=prior orphan stop tests only covered matching PID or unlocked lock; seam=none; no_claim=Windows orphan termination (POSIX-only)
    @unittest.skipIf(os.name == "nt", "requires POSIX orphan helper")
    def test_terminate_verified_orphan_fails_closed_when_lock_held_or_unreadable(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "orph"
            (out / "inputs").mkdir(parents=True)
            # 1. PID reused while worker.lock is still held -> must raise TimeoutError.
            with mock.patch.object(jobs_mod, "_pid_reused", return_value=True), \
                 mock.patch.object(jobs_mod, "probe_worker_lock", return_value="held"):
                with self.assertRaises(TimeoutError):
                    jobs_mod._terminate_verified_orphan(42424, "posix:old", out_dir=out)

            # 2. Leader and pgrp exited, but probe_worker_lock returns 'unreadable' -> must raise TimeoutError.
            with mock.patch.object(jobs_mod, "_pid_reused", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "probe_worker_lock", return_value="unreadable"):
                with self.assertRaises(TimeoutError):
                    jobs_mod._terminate_verified_orphan(42424, "posix:old", out_dir=out)

            # 3. os.killpg raises ProcessLookupError while worker.lock is still held -> must raise TimeoutError.
            with mock.patch.object(jobs_mod, "_pid_reused", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "_pid_identity_matches", return_value=True), \
                 mock.patch.object(jobs_mod, "probe_worker_lock", return_value="held"), \
                 mock.patch.object(jobs_mod.os, "killpg", side_effect=ProcessLookupError()):
                with self.assertRaises(TimeoutError):
                    jobs_mod._terminate_verified_orphan(42424, "posix:old", out_dir=out)

    # Value: protects=Jobs.stop() settling interrupted+stop_requested restoring _restore_operation='frame' and clearing drain_only; fails_when=stop() leaves record['operation']=='pipeline' and request.json drain flags stale; why_new=prior interrupted+stop_requested tests only exercised _snapshot(), not Jobs.stop(); seam=none; no_claim=live OS process teardown (mocked _record_owns_live_process)
    def test_stop_settling_interrupted_restores_drain_operation(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner = jobs_mod.Jobs(root, root / "wb")
            self.addCleanup(runner.close)
            out = root / "out_rst_stop"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "film", "operation": "pipeline", "drain_only": True, "_restore_operation": "frame"}),
                encoding="utf-8",
            )
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "rsts1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "interrupted", "error": "interrupted",
                "lang": "en", "operation": "pipeline", "operation_id": "op-rsts1",
                "stop_requested": True, "pid": 77722,
            }
            runner.records["rsts1"] = rec
            runner.save(rec)
            with mock.patch.object(runner, "_record_owns_live_process", return_value=(False, None)):
                code, snap = runner.stop("rsts1", operation_id="op-rsts1")
            self.assertEqual(code, 200)
            self.assertEqual(snap["status"], "stopped")
            self.assertEqual(runner.records["rsts1"]["operation"], "frame")
            saved_req = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_req["operation"], "frame")
            self.assertNotIn("drain_only", saved_req)
            self.assertNotIn("_restore_operation", saved_req)

    # Value: protects=h3ref/control.py _has_symlink_ancestor / open_safe_inputs_file against '<symlink>/..' lexical collapse and workbench/server.py /open-folder against POSIX symlinked ancestor bypass; fails_when=normpath collapses '<symlink>/..' before symlink check or POSIX /open-folder allows symlinked output_dir ancestor; why_new=prior ancestor tests did not traverse '<symlink>/..' or call /open-folder on a symlinked ancestor; seam=none; no_claim=NTFS junction traversal on Windows (POSIX symlink test)
    @unittest.skipIf(os.name == "nt", "requires POSIX symlinks")
    def test_dotdot_symlink_collapse_and_posix_open_folder_ancestor_rejected(self):
        from h3ref import control
        from workbench import segments as seg_mod
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            safe = root / "safe"
            safe.mkdir()
            victim = root / "victim"
            (victim / "sub").mkdir(parents=True)
            (victim / "job" / "inputs").mkdir(parents=True)
            (victim / "job" / "report.md").write_text("VICTIM_REPORT", encoding="utf-8")
            (victim / "job" / "inputs" / "request.json").write_text('{"kind":"film"}', encoding="utf-8")
            victim_ctrl = victim / "job" / "inputs" / "control.json"
            victim_ctrl.write_text('{"action":"keep"}', encoding="utf-8")

            link_sub = safe / "link_to_victim_sub"
            os.symlink(victim / "sub", link_sub)
            dotdot_out = Path(os.path.join(str(link_sub), "..", "job"))

            # 1. '<symlink>/..' must be rejected by _has_symlink_ancestor, control write/unlink, open_safe_inputs_file, and artifact path.
            self.assertTrue(control._has_symlink_ancestor(dotdot_out))
            self.assertIsNone(seg_mod.is_safe_output_artifact_path(dotdot_out, "report.md"))
            with self.assertRaises(OSError):
                control.write_control_file(dotdot_out, {"action": "pause"})
            control.unlink_control_file(dotdot_out)
            self.assertTrue(victim_ctrl.is_file())
            with self.assertRaises(PermissionError):
                control.open_safe_inputs_file(dotdot_out, "request.json")

            # 2. POSIX /api/jobs/<id>/open-folder rejects both direct symlinked ancestor and '<symlink>/..' without running subprocess.
            link_parent = root / "link_parent"
            os.symlink(victim, link_parent)
            app = create_app(storage=root / "wb", env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            for jid, out_val in (("of_anc", str(link_parent / "job")), ("of_dd", str(dotdot_out))):
                rec = {
                    "id": jid, "kind": "film", "demo": False, "output_dir": out_val,
                    "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                    "lang": "en", "operation": "pipeline",
                }
                runner.records[jid] = rec
                runner.save(rec)
            client = app.test_client()
            hdrs = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            with mock.patch("workbench.server.subprocess.run") as run_spy:
                for jid in ("of_anc", "of_dd"):
                    resp = client.post(f"/api/jobs/{jid}/open-folder", headers=hdrs)
                    self.assertEqual(resp.status_code, 400, f"{jid}: {resp.get_json()}")
                    self.assertEqual(resp.mimetype, "application/problem+json")
                    self.assertEqual(resp.get_json()["code"], "open_folder_unsafe_target")
                run_spy.assert_not_called()

    # Value: protects=workbench/server.py Windows local NTFS ancestor junction allowlisting and h3ref/control.py _normalize_platform_root_alias host-OS isolation; fails_when=POSIX _has_symlink_ancestor blocks valid Windows local ancestor junctions or mocked sys.platform='darwin' rewrites Linux /tmp to nonexistent /private/tmp; why_new=prior tests used unresolved macOS /var paths that hid Windows branch clash and did not assert non-Darwin /tmp preservation under mocked sys.platform='darwin'; seam=none; no_claim=real Win32 kernel NTFS reparse points
    def test_open_folder_windows_resolved_local_junction_and_host_alias_isolation(self):
        from h3ref import control
        from workbench.server import create_app

        # 1. On non-Darwin hosts, mocking sys.platform='darwin' must NOT rewrite /tmp to /private/tmp.
        with mock.patch.object(control, "_HOST_IS_DARWIN", False), \
             mock.patch.object(control.sys, "platform", "darwin"):
            norm = control._normalize_platform_root_alias(Path("/tmp/h3ref_linux_case/job"))
            self.assertEqual(norm, Path("/tmp/h3ref_linux_case/job"))

        # 2. Windows /open-folder allows a resolved local verbatim ancestor junction, while still rejecting '..'.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            local_parent = root / "win_junc"
            local_child = local_parent / "job_local"
            local_child.mkdir(parents=True)
            app = create_app(storage=root / "wb", env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            for jid, out_val in (
                ("win_ok", str(local_child)),
                ("win_dd", os.path.join(str(local_parent), "..", "win_junc", "job_local")),
            ):
                rec = {
                    "id": jid, "kind": "film", "demo": False, "output_dir": out_val,
                    "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                    "lang": "en", "operation": "pipeline",
                }
                runner.records[jid] = rec
                runner.save(rec)
            client = app.test_client()
            hdrs = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            real_readlink = os.readlink
            with mock.patch("workbench.server._is_windows", return_value=True), \
                 mock.patch.object(control, "is_reparse_or_symlink", side_effect=lambda p: Path(p) == local_parent), \
                 mock.patch(
                     "workbench.server.os.readlink",
                     side_effect=lambda p: "\\\\?\\C:\\Users\\alice\\real_work" if Path(p) == local_parent else real_readlink(p),
                 ), \
                 mock.patch("workbench.server.os.startfile", create=True) as m_start:
                r_ok = client.post("/api/jobs/win_ok/open-folder", headers=hdrs)
                self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
                m_start.assert_called_once()
                r_dd = client.post("/api/jobs/win_dd/open-folder", headers=hdrs)
                self.assertEqual(r_dd.status_code, 400)
                self.assertEqual(r_dd.get_json()["code"], "open_folder_unsafe_target")


class Step11SevenCoreFixesRegressionsTest(unittest.TestCase):
    """Regression tests for the 7 core Step 11 cross-model & gate findings."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        app = create_app(storage=root / ".workbench", env_path=root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=Jobs.resume() fail-closed on unreadable/symlinked worker.lock and _record_owns_live_process excluding stop_requested=True from is_archived_settled; fails_when=_try_acquire_resume_lock swallows OSError and mutates request.json/operation_id before worker fails, or GET flips pid-less interrupted+stop_requested with unreadable lock to stopped; why_new=prior resume lock tests only covered BlockingIOError and never tested symlinked worker.lock or stop_requested+unreadable lock; seam=none; no_claim=Windows kernel mutex ACLs (POSIX symlink/flock semantics)
    @unittest.skipIf(os.name == "nt", "requires POSIX symlinks and flock")
    def test_resume_unreadable_worker_lock_fails_closed_and_stop_requested_excluded_from_archived_settled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            # 1. Symlinked worker.lock causes POST /resume to fail closed (400) before mutating disk or operation_id.
            out = root / "res-bad-lock"
            (out / "inputs").mkdir(parents=True)
            req_path = out / "inputs" / "request.json"
            orig_req = {"kind": "one", "demo": True, "operation": "pipeline", "output_dir": str(out), "lang": "en"}
            req_path.write_text(json.dumps(orig_req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            decoy = root / "decoy.lock"
            decoy.write_text("", encoding="utf-8")
            os.symlink(decoy, out / "inputs" / "worker.lock")

            rec = {
                "id": "rbad1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-keep-1",
            }
            runner.records["rbad1"] = rec
            runner.save(rec)
            with mock.patch.object(runner, "launch") as m_launch:
                resp = client.post("/api/jobs/rbad1/resume", headers=headers)
            self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
            m_launch.assert_not_called()
            self.assertEqual(runner.records["rbad1"]["operation_id"], "op-keep-1")
            self.assertEqual(runner.records["rbad1"]["status"], "paused")
            self.assertEqual(json.loads(req_path.read_text(encoding="utf-8")), orig_req)

            # 2. PID-less interrupted + stop_requested=True with unreadable worker.lock must NOT flip to stopped.
            rec_sr = {
                "id": "rsr1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "interrupted", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-sr1", "stop_requested": True,
            }
            runner.records["rsr1"] = rec_sr
            runner.save(rec_sr)
            owned, _ = runner._record_owns_live_process(rec_sr, mutate_stale=False)
            self.assertTrue(owned)
            snap = client.get("/api/jobs/rsr1?include_logs=0", headers=headers)
            self.assertEqual(snap.status_code, 200)
            self.assertEqual(snap.get_json()["status"], "interrupted")

    # Value: protects=Jobs.delete/_snapshot/_compute_disk_summary and scripts/prepare_downgrade.py fail-closed on OSError/PermissionError directory stats instead of Path.is_dir/glob swallowing errors; fails_when=EACCES on output_dir or storage/jobs bypasses DeleteBlockedError, sets state_unreadable=False, or lets prepare_downgrade exit 0; why_new=prior tests only tested missing directories or symlinks, never EACCES/OSError swallowed by Path.is_dir and Path.glob; seam=none; no_claim=real Windows NTFS ACLs (uses os.stat/scandir OSError injection and POSIX chmod where applicable)
    def test_delete_snapshot_summary_and_prepare_downgrade_fail_closed_on_oserror_dirs(self):
        from scripts import prepare_downgrade as pd
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            out = root / "eacces-out"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            rec = {
                "id": "ea1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-ea1",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            runner.records["ea1"] = rec
            runner.save(rec)

            real_stat = os.stat
            out_s = os.fspath(out)

            def _eacces_out(p, *a, **kw):
                if os.fspath(p) == out_s:
                    raise PermissionError(13, "Permission denied", out_s)
                return real_stat(p, *a, **kw)

            with mock.patch("workbench.jobs.os.stat", side_effect=_eacces_out):
                self.assertEqual(jobs_mod._probe_output_dir_state(out), "unreadable")
                snap = runner.snapshot("ea1", include_logs=False)
                self.assertTrue(snap["state_unreadable"])
                disk_sum = runner._compute_disk_summary(rec)
                self.assertTrue(disk_sum["state_unreadable"])
                del_resp = client.delete("/api/jobs/ea1", headers=headers)
                self.assertEqual(del_resp.status_code, 400, del_resp.get_data(as_text=True))
                self.assertEqual(del_resp.get_json()["code"], "job_delete_unsettled_tasks")

            # prepare_downgrade fails closed on unreadable storage/jobs dir (scandir PermissionError)
            st_dir = root / "pd-st"
            (st_dir / "jobs").mkdir(parents=True)
            with mock.patch("scripts.prepare_downgrade.os.scandir", side_effect=PermissionError(13, "denied")):
                cnt, ids, blockers = pd.prepare_downgrade(st_dir)
            self.assertEqual(cnt, 0)
            self.assertTrue(blockers, "expected blocker on unreadable storage/jobs")

            # prepare_downgrade fails closed on unreadable out_dir even for succeeded film job on Windows
            film_out = root / "pd-film-eacces"
            (film_out / "inputs").mkdir(parents=True)
            (st_dir / "jobs" / "f1.json").write_text(json.dumps({
                "id": "f1", "kind": "film", "demo": False, "output_dir": str(film_out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")
            film_s = os.fspath(film_out)

            def _eacces_film(p, *a, **kw):
                if os.fspath(p) == film_s:
                    raise PermissionError(13, "denied", film_s)
                return real_stat(p, *a, **kw)

            with mock.patch.object(pd, "worker_locked", return_value=False), \
                 mock.patch("workbench.jobs.os.stat", side_effect=_eacces_film):
                cnt2, _, blockers2 = pd.prepare_downgrade(st_dir)
            self.assertEqual(cnt2, 0)
            self.assertTrue(any("unreadable" in b for b in blockers2), blockers2)

    # Value: protects=Jobs.delete() and prepare_downgrade() against missing staged inputs/segment-<rev>/state.json bypassing unsettled-task protection when segment-edit.json still exists; fails_when=missing staged state.json is treated as empty and delete/downgrade proceed without force; why_new=prior missing-state tests only deleted top-level state.json or segment-edit.json, never inputs/segment-<rev>/state.json; seam=none; no_claim=external disk sync
    def test_missing_staged_segment_state_blocks_unforced_delete_and_prepare_downgrade(self):
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            out = root / "seg-missing-staged"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {"0": {"cny": 0.1, "file": "clips/seg1.mp4"}}}), encoding="utf-8")
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": "rev99", "applied": False, "publishing": False, "generated": False,
            }), encoding="utf-8")
            # Intentionally omit inputs/segment-rev99/state.json while record flags has_unsettled_tasks=True.
            rec = {
                "id": "segmiss1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-sm1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            runner.records["segmiss1"] = rec
            runner.save(rec)

            del_resp = client.delete("/api/jobs/segmiss1", headers=headers)
            self.assertEqual(del_resp.status_code, 400, del_resp.get_data(as_text=True))
            body = del_resp.get_json()
            self.assertEqual(body["code"], "job_delete_unsettled_tasks")
            self.assertTrue(any("segment-rev99" in str(item.get("file", "")) for item in body["context"]["blocking_items"]), body)

            runner.close()
            cnt, _, blockers = pd.prepare_downgrade(runner.storage)
            self.assertEqual(cnt, 0)
            self.assertTrue(any("segment-rev99" in b for b in blockers), blockers)

    # Value: protects=Jobs._finalize_run_locked retaining POSIX worker_lock_handle while cleanup_failed=True and releasing without deadlock once orphan exits; fails_when=finally closes worker_lock_handle on cleanup_failed=True letting CLI take lock concurrently, or parent self-blocks forever after orphan dies; why_new=prior cleanup_failed tests never verified POSIX flock stays held after _finalize_run_locked and clears once orphan exits; seam=none; no_claim=Windows kernel Job Objects (POSIX flock test)
    @unittest.skipIf(os.name == "nt", "requires POSIX flock")
    def test_cleanup_failed_retains_posix_worker_lock_until_orphan_exits(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, _, _ = self._make_app(root)
            runner = app.extensions["jobs"]

            out = root / "cf-lock"
            (out / "inputs").mkdir(parents=True)
            lock_handle = jobs_mod._acquire_posix_worker_lock(out)
            self.assertIsNotNone(lock_handle)

            fake_child = mock.Mock(pid=999998)
            fake_child.poll.return_value = None  # Orphan still alive.
            rec = {
                "id": "cfl1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "interrupted", "error": "cleanup failed",
                "lang": "en", "operation": "pipeline", "operation_id": "op-cfl1",
                "pid": 999998, "cleanup_failed": True,
            }
            runner.records["cfl1"] = rec
            runner.save(rec)
            run_state = jobs_mod.RunState("op-cfl1")
            runner._finalize_run_locked(
                "cfl1", rec, {"kind": "one", "demo": True, "output_dir": str(out)},
                run_state, fake_child, cleanup_failed=True, worker_lock_handle=lock_handle,
            )

            # While orphan is alive, POSIX flock MUST remain held so direct CLI cannot enter output_dir.
            self.assertIn("cfl1", runner._uncleaned_worker_locks)
            self.assertEqual(jobs_mod.probe_worker_lock(out), "held")
            owned_alive, _ = runner._record_owns_live_process(rec, mutate_stale=True)
            self.assertTrue(owned_alive)
            self.assertEqual(jobs_mod.probe_worker_lock(out), "held")

            # Once orphan exits, parent releases its retained lock and resolves cleanup_failed without deadlocking.
            fake_child.poll.return_value = 0
            with mock.patch("workbench.jobs._posix_group_alive", return_value=False), \
                 mock.patch("workbench.jobs.process_alive", return_value=False):
                owned_dead, _ = runner._record_owns_live_process(rec, mutate_stale=True)
            self.assertFalse(owned_dead)
            self.assertNotIn("cfl1", runner._uncleaned_worker_locks)
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")
            self.assertFalse(rec.get("cleanup_failed"))
            self.assertTrue(rec.get("cleanup_resolved"))

    # Value: protects=edit_frame() serialized frame-edit.json size cap before disk writes and POSIX worker.lock holding across continue_film(), start_video_operation(), and prepare_downgrade() commits; fails_when=oversized frame-edit.json is written exceeding SAFE_JSON_MAX_BYTES or commit writes execute with worker.lock unlocked; why_new=prior tests only checked request.json size cap and resume() lock holding, not frame-edit.json cap or continue/video_op/downgrade lock holding; seam=none; no_claim=Windows flock (POSIX lock check skipped on nt)
    def test_frame_edit_size_cap_and_lock_held_during_continue_video_op_and_downgrade(self):
        from PIL import Image
        from h3ref import control
        from scripts import prepare_downgrade as pd
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "lock-cap-film"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#335577").save(out / "frames" / f"{key}.png")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            base_req = {
                "kind": "film", "demo": True, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(base_req), encoding="utf-8")
            rec = {
                "id": "lcf1", "kind": "film", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-lcf1",
            }
            runner.records["lcf1"] = rec
            runner.save(rec)

            # 1. Oversized frame-edit.json is rejected BEFORE writing frame-edit.json or archiving old draft.
            prev_draft = {"key": "s1-2", "prompt": "old failed", "error": "boom", "applied": False}
            fe_path = out / "inputs" / "frame-edit.json"
            fe_path.write_text(json.dumps(prev_draft), encoding="utf-8")
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 256), \
                 mock.patch.object(runner, "launch") as m_launch:
                resp_big = client.post("/api/jobs/lcf1/frames/s1-1", json={"prompt": "x" * 400}, headers=headers)
            self.assertEqual(resp_big.status_code, 400, resp_big.get_data(as_text=True))
            m_launch.assert_not_called()
            self.assertEqual(json.loads(fe_path.read_text(encoding="utf-8")), prev_draft)
            self.assertEqual(json.loads((out / "state.json").read_text(encoding="utf-8"))["frames"], {})

            if os.name == "nt":
                return

            # 2. continue_film holds POSIX worker.lock WHILE committing review.json to disk.
            fe_path.unlink()
            snap = client.get("/api/jobs/lcf1?include_logs=0", headers=headers).get_json()
            real_write_json = jobs_mod.write_json
            continue_lock_states = []

            def _spy_write_continue(path, data):
                if Path(path).name == "review.json":
                    continue_lock_states.append(jobs_mod.probe_worker_lock(out))
                return real_write_json(path, data)

            with mock.patch("workbench.jobs.write_json", side_effect=_spy_write_continue), \
                 mock.patch.object(runner, "launch"):
                r_ct = client.post(
                    "/api/jobs/lcf1/continue",
                    json={"approved": True, "review_version": snap["review"]["version"]},
                    headers=headers,
                )
            self.assertEqual(r_ct.status_code, 200, r_ct.get_data(as_text=True))
            self.assertTrue(continue_lock_states)
            self.assertEqual(set(continue_lock_states), {"held"})
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")

            # 3. start_video_operation holds POSIX worker.lock WHILE committing rewrite/segment state.
            rec.update(status="succeeded", operation="pipeline")
            runner.save(rec)
            (out / "inputs" / "request.json").write_text(json.dumps({**base_req, "operation": "pipeline"}), encoding="utf-8")
            vid_lock_states = []

            def _spy_write_vid(path, data):
                if Path(path).name == "request.json":
                    vid_lock_states.append(jobs_mod.probe_worker_lock(out))
                return real_write_json(path, data)

            with mock.patch("workbench.jobs.write_json", side_effect=_spy_write_vid), \
                 mock.patch.object(runner, "launch"):
                r_vo = client.post("/api/jobs/lcf1/segments/rewrite", json={"scope": "missing"}, headers=headers)
            self.assertEqual(r_vo.status_code, 200, r_vo.get_data(as_text=True))
            self.assertEqual(vid_lock_states, ["held"])
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")

            # 4. prepare_downgrade holds POSIX worker.lock WHILE rewriting paused job record to interrupted.
            rec.update(status="paused", operation="pipeline")
            runner.save(rec)
            runner.close()
            pd_lock_states = []
            real_pd_write = pd.write_json

            def _spy_pd_write(path, data):
                pd_lock_states.append(jobs_mod.probe_worker_lock(out))
                return real_pd_write(path, data)

            with mock.patch("scripts.prepare_downgrade.write_json", side_effect=_spy_pd_write):
                cnt, ids, blockers = pd.prepare_downgrade(runner.storage)
            self.assertEqual((cnt, ids, blockers), (1, ["lcf1"], []))
            self.assertEqual(pd_lock_states, ["held"])
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")


class ShipStep7FinalCoverageGapsTest(unittest.TestCase):
    """Targeted coverage tests for remaining Step 7 audit gaps in jobs.py and storyboard.py."""

    def _make_app(self, root: Path):
        from workbench.server import create_app

        app = create_app(storage=root / ".workbench", env_path=root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
        return app, app.test_client(), headers

    # Value: protects=start_video_operation(operation='segment') serialized segment-edit.json size cap before disk writes AND two-phase before_video_launch POSIX worker.lock release + Phase-2 re-acquisition contention in continue_film, start_video_operation, and resume; fails_when=oversized segment prompt writes segment-edit.json > SAFE_JSON_MAX_BYTES, probe holds worker.lock while blocking externally, or Phase 2 skips worker.lock re-acquisition when a concurrent CLI process grabs the lock mid-probe (corrupting disk state or leaving _probing_launch wedged); why_new=prior lock tests ran demo=True or before_video_launch=None and never exercised segment-edit.json size cap or Phase-2 probe lock contention; seam=none; no_claim=live ComfyUI/Colab network probe or Windows locking semantics (POSIX flock sub-checks skipped on nt)
    def test_segment_edit_size_cap_and_two_phase_probe_worker_lock_contention(self):
        from PIL import Image
        from h3ref import control, film as film_mod
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "probe-lock-film"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#335577").save(out / "frames" / f"{key}.png")
            clip1 = out / "clips" / "seg1.mp4"
            clip1.write_bytes(b"fake-mp4-data")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "state.json").write_text(
                json.dumps({"frames": {}, "segs": {"0": {"file": str(clip1), "cny": 0.1, "h3": "h3 text", "zh": "zh text"}}}),
                encoding="utf-8",
            )
            base_req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(base_req), encoding="utf-8")
            rec = {
                "id": "lcp1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-lcp1",
            }
            runner.records["lcp1"] = rec
            runner.save(rec)
            snap0 = client.get("/api/jobs/lcp1?include_logs=0", headers=headers).get_json()
            rev_ver = snap0["review"]["version"]
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_ver, "dirty_segments": []}), encoding="utf-8"
            )
            snap_ready = client.get("/api/jobs/lcp1?include_logs=0", headers=headers).get_json()
            seg_ver = snap_ready["segments"][0]["version"]
            seg_prompt_ver = snap_ready["segments"][0]["prompt_version"]

            live_env = {"RUNNINGHUB_API_KEY": "test-rh-key", "LLM_API_KEY": "test-llm-key", "VIDEO_PROVIDER": "runninghub"}
            runner.env_provider = lambda: dict(live_env)

            # 1. Oversized segment-edit.json payload is rejected BEFORE writing segment-edit.json or launching.
            req_bytes = (out / "inputs" / "request.json").stat().st_size
            cap_bytes = max(4096, req_bytes + 1024)
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", cap_bytes), \
                 mock.patch.object(runner, "launch") as m_launch:
                resp_big = client.post(
                    "/api/jobs/lcp1/segments/1/regenerate",
                    json={
                        "version": seg_ver,
                        "prompt": "x" * (cap_bytes + 512),
                        "prompt_format": "source",
                        "prompt_version": seg_prompt_ver,
                    },
                    headers=headers,
                )
            self.assertEqual(resp_big.status_code, 400, resp_big.get_data(as_text=True))
            self.assertEqual(resp_big.mimetype, "application/problem+json")
            big_body = resp_big.get_json()
            self.assertEqual(big_body.get("code"), "invalid")
            self.assertEqual(big_body.get("field"), "prompt")
            m_launch.assert_not_called()
            self.assertFalse((out / "inputs" / "segment-edit.json").exists())

            if os.name == "nt":
                return

            # 2. Two-phase before_video_launch probing: worker.lock MUST be unlocked during external probe,
            #    and if a concurrent CLI acquires worker.lock before Phase 2, continue_film / start_video_operation /
            #    resume must fail closed with InputError('alive'), write zero mutations, and clear _probing_launch.
            def _assert_probe_contention(call_fn, check_unchanged_fn):
                observed = {"probe_lock_state": None}
                cli_cm = None

                def _contending_probe(_req, _env):
                    nonlocal cli_cm
                    observed["probe_lock_state"] = jobs_mod.probe_worker_lock(out)
                    cli_cm = film_mod.hold_posix_worker_lock(out)
                    cli_cm.__enter__()

                runner.before_video_launch = _contending_probe
                try:
                    with mock.patch.object(runner, "launch") as m_launch_c:
                        with self.assertRaises(jobs_mod.InputError) as ctx:
                            call_fn()
                    self.assertEqual(ctx.exception.key, "alive")
                    self.assertEqual(observed["probe_lock_state"], "unlocked")
                    self.assertFalse(runner.is_probing_launch())
                    m_launch_c.assert_not_called()
                    check_unchanged_fn()
                finally:
                    if cli_cm is not None:
                        cli_cm.__exit__(None, None, None)

            # 2a. start_video_operation(operation='segment') Phase-2 lock contention.
            _assert_probe_contention(
                lambda: runner.start_video_operation(
                    "lcp1", "segment", dict(live_env), version=seg_ver, number=1,
                    prompt="short edit", prompt_format="source", prompt_version=seg_prompt_ver,
                ),
                lambda: self.assertFalse((out / "inputs" / "segment-edit.json").exists()),
            )

            # 2b. continue_film() Phase-2 lock contention, followed by uncontended Phase-2 holding lock during commit.
            (out / "inputs" / "review.json").unlink()
            (out / "inputs" / "request.json").write_text(json.dumps({**base_req, "operation": "frames"}), encoding="utf-8")
            rec.update(status="succeeded", operation="frames")
            runner.save(rec)
            snap_ct = client.get("/api/jobs/lcp1?include_logs=0", headers=headers).get_json()
            _assert_probe_contention(
                lambda: runner.continue_film(
                    "lcp1", dict(live_env), confirmation={"approved": True, "review_version": snap_ct["review"]["version"]}
                ),
                lambda: self.assertFalse((out / "inputs" / "review.json").exists()),
            )
            probe_states = []
            commit_lock_states = []
            real_write_json = jobs_mod.write_json

            def _ok_probe(_req, _env):
                probe_states.append(jobs_mod.probe_worker_lock(out))

            def _spy_write(path, data):
                if Path(path).name == "review.json":
                    commit_lock_states.append(jobs_mod.probe_worker_lock(out))
                return real_write_json(path, data)

            runner.before_video_launch = _ok_probe
            with mock.patch("workbench.jobs.write_json", side_effect=_spy_write), \
                 mock.patch.object(runner, "launch"):
                runner.continue_film(
                    "lcp1", dict(live_env), confirmation={"approved": True, "review_version": snap_ct["review"]["version"]}
                )
            self.assertEqual(probe_states, ["unlocked"])
            self.assertTrue(commit_lock_states)
            self.assertEqual(set(commit_lock_states), {"held"})
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")
            self.assertFalse(runner.is_probing_launch())

            # 2c. resume() Phase-2 lock contention.
            rec.update(status="paused", operation="pipeline", operation_id="op-lcp-res")
            runner.save(rec)
            paused_req = {**base_req, "operation": "pipeline"}
            (out / "inputs" / "request.json").write_text(json.dumps(paused_req), encoding="utf-8")
            _assert_probe_contention(
                lambda: runner.resume("lcp1", dict(live_env), operation_id="op-lcp-res"),
                lambda: self.assertEqual(runner.records["lcp1"]["status"], "paused"),
            )
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")

    # Value: protects=Jobs.__init__ _spawn_orphan_stop_recovery failure branch when _terminate_verified_orphan raises during post-restart recovery of status='stopping'; fails_when=failed orphan termination clears pid/pid_identity, transitions stopping to stopped, wedges in stopping, or returns HTTP 200 instead of 500 RFC 9457 job_stop_cleanup_failed to retried /stop; why_new=test_pid_reuse_identity_guard_and_stopping_crash_recovery only tested successful orphan termination; seam=none; no_claim=real OS unkillable D-state process (simulated via _terminate_verified_orphan raising TimeoutError)
    def test_orphan_stop_recovery_failure_persists_cleanup_failed_and_returns_500_rfc9457(self):
        from workbench import jobs as jobs_mod
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st = root / ".workbench"
            (st / "jobs").mkdir(parents=True)
            out = root / "orphan-fail-out"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            job_json = st / "jobs" / "ostp1.json"
            job_json.write_text(json.dumps({
                "id": "ostp1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "stopping", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-ostp1",
                "pid": 66667, "pid_identity": "posix:REAL_ORPHAN_TIME",
            }), encoding="utf-8")

            allow_fail = threading.Event()
            term_entered = threading.Event()

            def _failing_terminate(pid, expected_id, out_dir, *, expected_operation_id):
                self.assertEqual(pid, 66667)
                self.assertEqual(expected_id, "posix:REAL_ORPHAN_TIME")
                self.assertEqual(expected_operation_id, "op-ostp1")
                term_entered.set()
                allow_fail.wait(timeout=5.0)
                raise TimeoutError("orphan process refused SIGKILL")

            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            with mock.patch.object(jobs_mod, "worker_locked", return_value=True), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "capture_process_identity", return_value="posix:REAL_ORPHAN_TIME"), \
                 mock.patch.object(jobs_mod, "_terminate_verified_orphan", side_effect=_failing_terminate):
                app = create_app(storage=st, env_path=root / ".env")
                self.addCleanup(app.extensions["jobs"].close)
                runner = app.extensions["jobs"]
                client = app.test_client()
                self.assertTrue(term_entered.wait(timeout=3.0))

                def _release():
                    time.sleep(0.05)
                    allow_fail.set()

                threading.Thread(target=_release, daemon=True).start()
                resp = client.post(
                    "/api/jobs/ostp1/stop",
                    json={"operation_id": "op-ostp1", "wait_seconds": 3.0},
                    headers=headers,
                )
                self.assertEqual(resp.status_code, 500, resp.get_data(as_text=True))
                self.assertEqual(resp.mimetype, "application/problem+json")
                body = resp.get_json()
                self.assertEqual(body["code"], "job_stop_cleanup_failed")
                self.assertEqual(body["recovery"]["action"], "ask_human")
                self.assertEqual(body["job"]["status"], "failed")
                self.assertTrue(body["job"]["cleanup_failed"])
                self.assertEqual(runner.records["ostp1"]["status"], "failed")
                self.assertTrue(runner.records["ostp1"]["cleanup_failed"])
                self.assertEqual(runner.records["ostp1"].get("pid"), 66667)
                self.assertEqual(runner.records["ostp1"].get("pid_identity"), "posix:REAL_ORPHAN_TIME")
                persisted = json.loads(job_json.read_text(encoding="utf-8"))
                self.assertEqual(persisted["status"], "failed")
                self.assertTrue(persisted["cleanup_failed"])
                self.assertEqual(persisted.get("pid"), 66667)
                with self.assertRaises(jobs_mod.InputError) as avail_ctx:
                    runner.available()
                self.assertEqual(avail_ctx.exception.key, "alive")
                del_resp = client.delete("/api/jobs/ostp1", headers=headers)
                self.assertEqual(del_resp.status_code, 400)
                self.assertEqual(del_resp.get_json()["code"], "job_delete_active")

    # Value: protects=Jobs.close() releasing retained _uncleaned_worker_locks/_pending_worker_locks AND Jobs.run() honoring self.closing=True pre-spawn and post-wait on 0-exit; fails_when=close() leaks POSIX flocks on shutdown, run() spawns subprocess after closing=True, or run() marks a shutdown-interrupted 0-exit worker as succeeded and mutates review/report files; why_new=no existing test exercises self.closing inside Jobs.run() or Jobs.close() releasing retained worker lock handles; seam=none; no_claim=Python atexit teardown ordering (calls close() directly)
    def test_jobs_close_releases_retained_locks_and_run_closing_guards(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Jobs.close() closes and clears retained _uncleaned_worker_locks and _pending_worker_locks.
            if os.name != "nt":
                r1 = jobs_mod.Jobs(root, root / "st1")
                out1 = root / "out1"
                out2 = root / "out2"
                (out1 / "inputs").mkdir(parents=True)
                (out2 / "inputs").mkdir(parents=True)
                lh1 = jobs_mod._acquire_posix_worker_lock(out1)
                lh2 = jobs_mod._acquire_posix_worker_lock(out2)
                r1._uncleaned_worker_locks["cls1"] = lh1
                r1._pending_worker_locks["cls2"] = lh2
                self.assertEqual(jobs_mod.probe_worker_lock(out1), "held")
                self.assertEqual(jobs_mod.probe_worker_lock(out2), "held")
                r1.close()
                self.assertTrue(r1.closing)
                self.assertEqual(r1._uncleaned_worker_locks, {})
                self.assertEqual(r1._pending_worker_locks, {})
                self.assertEqual(jobs_mod.probe_worker_lock(out1), "unlocked")
                self.assertEqual(jobs_mod.probe_worker_lock(out2), "unlocked")

            # 2. Pre-spawn self.closing=True in Jobs.run(): never spawns child, settles to interrupted, releases lock.
            r2 = jobs_mod.Jobs(root, root / "st2")
            self.addCleanup(r2.close)
            out_pre = root / "out-pre"
            (out_pre / "inputs").mkdir(parents=True)
            rec_pre = {
                "id": "pre1", "kind": "one", "demo": True, "output_dir": str(out_pre),
                "created_at": "2026-12-01T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-pre1",
            }
            r2.records["pre1"] = rec_pre
            r2.save(rec_pre)
            rs_pre = jobs_mod.RunState("op-pre1")
            r2._run_states["pre1"] = rs_pre
            r2.closing = True
            lh_pre = jobs_mod._acquire_posix_worker_lock(out_pre) if os.name != "nt" else None
            with mock.patch.object(jobs_mod.subprocess, "Popen", side_effect=AssertionError("must not spawn when closing")):
                r2.run(rec_pre, {"kind": "one", "demo": True, "output_dir": str(out_pre)}, {}, rs_pre, worker_lock_handle=lh_pre)
            self.assertEqual(rec_pre["status"], "interrupted")
            self.assertTrue(rs_pre.event.is_set())
            self.assertEqual(rs_pre.outcome.status, "interrupted")
            if os.name != "nt":
                self.assertEqual(jobs_mod.probe_worker_lock(out_pre), "unlocked")

            # 3. Post-wait self.closing=True when child exits 0: settles to interrupted (NOT succeeded) and skips output sync.
            r3 = jobs_mod.Jobs(root, root / "st3")
            self.addCleanup(r3.close)
            out_post = root / "out-post"
            (out_post / "inputs").mkdir(parents=True)
            rec_post = {
                "id": "post1", "kind": "one", "demo": True, "output_dir": str(out_post),
                "created_at": "2026-12-01T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-post1",
            }
            r3.records["post1"] = rec_post
            r3.save(rec_post)
            rs_post = jobs_mod.RunState("op-post1")
            r3._run_states["post1"] = rs_post

            class _ClosingChild:
                def __init__(self, *a, **kw):
                    self.pid = 54329
                    self.stdout = iter([])
                    self._rc = 0
                def poll(self):
                    return self._rc
                def wait(self, timeout=None):
                    r3.closing = True
                    return self._rc

            with mock.patch.object(jobs_mod.subprocess, "Popen", side_effect=_ClosingChild), \
                 mock.patch.object(jobs_mod, "stop_child"), \
                 mock.patch.object(jobs_mod, "stop_posix_descendants_on_exit"), \
                 mock.patch.object(r3, "_sync_completed_outputs_on_zero_exit", side_effect=AssertionError("must not sync on closing")):
                r3.run(rec_post, {"kind": "one", "demo": True, "output_dir": str(out_post)}, {}, rs_post)
            self.assertEqual(rec_post["status"], "interrupted")
            self.assertTrue(rs_post.event.is_set())
            self.assertEqual(rs_post.outcome.status, "interrupted")

    # Value: protects=storyboard.can_edit_frames() and Jobs.edit_frame() on paused and stopped film jobs across pipeline, incomplete frames, and errorless task_pending frame-edit states; fails_when=paused/stopped blocks valid frame edits on pipeline jobs, leaks stale drain_only into frame edits, allows editing healthy frames during an incomplete paused/stopped frames batch, or overwrites an errorless task_pending frame-edit; why_new=prior edit_frame tests only targeted succeeded/failed/interrupted jobs and never verified the paused/stopped expansion in storyboard.can_edit_frames and Jobs.edit_frame; seam=none; no_claim=live Apimart frame generation (mocks runner.launch)
    def test_edit_frame_and_can_edit_frames_on_paused_and_stopped_film_jobs(self):
        from PIL import Image
        from workbench import storyboard as sb_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "ef-paused-stopped"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#335577").save(out / "frames" / f"{key}.png")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")

            for st_name in ("paused", "stopped"):
                with self.subTest(status=st_name):
                    fe_path = out / "inputs" / "frame-edit.json"
                    fe_path.unlink(missing_ok=True)
                    (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                    req_pipe = {
                        "kind": "film", "demo": True, "operation": "pipeline", "frames": "shot",
                        "output_dir": str(out), "film": script, "lang": "en",
                        "drain_only": True, "drain_no_assemble": True,
                    }
                    (out / "inputs" / "request.json").write_text(json.dumps(req_pipe), encoding="utf-8")
                    rec = {
                        "id": "efps1", "kind": "film", "demo": True, "output_dir": str(out),
                        "created_at": "2026-12-01T00:00:00+0000", "status": st_name, "error": None,
                        "lang": "en", "operation": "pipeline", "operation_id": f"op-{st_name}",
                    }
                    runner.records["efps1"] = rec
                    runner.save(rec)

                    # 1. Pipeline paused/stopped allows frame edit and clears stale drain flags.
                    self.assertTrue(sb_mod.can_edit_frames(req_pipe, st_name))
                    with mock.patch.object(runner, "launch") as m_launch:
                        r_ok = client.post("/api/jobs/efps1/frames/s1-1", json={"prompt": f"edited in {st_name}"}, headers=headers)
                    self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
                    m_launch.assert_called_once()
                    saved_req = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
                    self.assertEqual(saved_req["operation"], "frame")
                    self.assertNotIn("drain_only", saved_req)
                    self.assertNotIn("drain_no_assemble", saved_req)

                    # 2. Incomplete frames batch paused/stopped rejects healthy frame edit, allows failed frame edit.
                    fe_path.unlink(missing_ok=True)
                    (out / "inputs" / "demo-frames.json").write_text(
                        json.dumps({"frames": {"s1-2": {"error": "frame failed"}}}), encoding="utf-8"
                    )
                    req_frames = {**req_pipe, "operation": "frames"}
                    req_frames.pop("drain_only", None)
                    req_frames.pop("drain_no_assemble", None)
                    (out / "inputs" / "request.json").write_text(json.dumps(req_frames), encoding="utf-8")
                    rec.update(status=st_name, operation="frames")
                    runner.save(rec)
                    with mock.patch.object(runner, "launch") as m_launch_h:
                        r_healthy = client.post("/api/jobs/efps1/frames/s1-1", json={"prompt": "should reject"}, headers=headers)
                    self.assertEqual(r_healthy.status_code, 400, r_healthy.get_data(as_text=True))
                    m_launch_h.assert_not_called()

                    with mock.patch.object(runner, "launch") as m_launch_f:
                        r_failed = client.post("/api/jobs/efps1/frames/s1-2", json={"prompt": "fix failed frame"}, headers=headers)
                    self.assertEqual(r_failed.status_code, 200, r_failed.get_data(as_text=True))
                    m_launch_f.assert_called_once()

                    # 3. operation='frame' paused/stopped with errorless task_pending rejects edit & can_edit_frames=False.
                    pending_tp = {"key": "s1-1", "prompt": "in-flight", "revision": "revtp", "task": "api-live-1", "applied": False}
                    fe_path.write_text(json.dumps(pending_tp), encoding="utf-8")
                    req_frame = {**req_frames, "operation": "frame"}
                    (out / "inputs" / "request.json").write_text(json.dumps(req_frame), encoding="utf-8")
                    rec.update(status=st_name, operation="frame")
                    runner.save(rec)
                    self.assertFalse(sb_mod.can_edit_frames(req_frame, st_name))
                    with mock.patch.object(runner, "launch") as m_launch_tp:
                        r_tp = client.post("/api/jobs/efps1/frames/s1-1", json={"prompt": "overwrite attempt"}, headers=headers)
                    self.assertEqual(r_tp.status_code, 400, r_tp.get_data(as_text=True))
                    m_launch_tp.assert_not_called()
                    self.assertEqual(json.loads(fe_path.read_text(encoding="utf-8")), pending_tp)


class ShipPass1SecurityAndRedTeamRegressionsTest(unittest.TestCase):
    """Regressions for Step 9 Pass 1 specialist and red-team findings."""

    def _make_app(self, root: Path):
        from workbench import server
        env_path = root / ".env"
        env_path.write_text("", encoding="utf-8")
        app = server.create_app(storage=root / ".workbench", env_path=env_path)
        self.addCleanup(app.extensions["jobs"].close)
        return app, app.test_client(), {"X-Workbench": "1", "Host": "127.0.0.1:7860"}

    # Value: protects=rewrite_segment and prepare_rewrite_prompts SAFE_JSON_MAX_BYTES enforcement before disk mutations; fails_when=>10 MiB prompt writes unreadable inputs/prompt-rewrite.json or unlinks pending segment-edit.json; why_new=prior cap tests only covered request.json, frame-edit.json, and segment-edit.json; seam=none; no_claim=live LLM rewrite execution
    def test_rewrite_segment_and_batch_prompts_enforce_safe_json_max_bytes(self):
        from h3ref import control
        from workbench import inputs as inputs_mod
        from workbench import segments as seg_mod
        from workbench import storyboard as sb_mod
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "rw-cap"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#224466").save(out / "frames" / f"{key}.png")
            (out / "clips" / "seg1.mp4").write_bytes(b"fake-mp4")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "pipeline", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"file": str(out / "frames/s1-1.png")}, "s1-2": {"file": str(out / "frames/s1-2.png")}},
                "segs": {"0": {"zh": "orig", "h3": "h3 text", "h3_source": "orig", "file": str(out / "clips/seg1.mp4")}},
            }), encoding="utf-8")
            rec = {
                "id": "rwcap1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-rwcap1",
            }
            runner.records["rwcap1"] = rec
            runner.save(rec)
            # Confirm storyboard review so segment operations are permitted.
            snap0 = runner.snapshot("rwcap1", include_logs=False)
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": snap0["review"]["version"], "dirty_segments": []}),
                encoding="utf-8",
            )
            snap1 = runner.snapshot("rwcap1", include_logs=False)
            pver = snap1["segments"][0]["prompt_version"]

            # Seed a pending segment-edit.json that must NOT be unlinked when rewrite is rejected.
            pending_se = {"number": 1, "revision": "revkeep1", "applied": False, "prompt": "draft", "prompt_format": "source"}
            (out / "inputs" / "segment-edit.json").write_text(json.dumps(pending_se), encoding="utf-8")
            (out / "inputs" / "segment-revkeep1").mkdir(parents=True)
            (out / "inputs" / "segment-revkeep1" / "state.json").write_text(json.dumps({"segs": {}}), encoding="utf-8")

            client.post("/api/config", json={"LLM_API_KEY": "sk-test", "persist": False}, headers=headers)
            huge_prompt = "X" * (control.SAFE_JSON_MAX_BYTES - 1024)
            with mock.patch.object(runner, "launch") as m_launch:
                resp = client.post(
                    "/api/jobs/rwcap1/segments/1/rewrite",
                    json={"prompt": huge_prompt, "prompt_format": "source", "prompt_version": pver},
                    headers=headers,
                )
            self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
            self.assertEqual(resp.get_json().get("code"), "invalid")
            self.assertEqual(resp.get_json().get("field"), "prompt")
            m_launch.assert_not_called()
            self.assertFalse((out / "inputs" / "prompt-rewrite.json").exists())
            self.assertTrue((out / "inputs" / "segment-edit.json").exists())

            # Direct prepare_rewrite_prompts batch size cap check (cap > state.json & segment-edit.json)
            # must reject with InputError('invalid', field='prompt') BEFORE unlinking segment-edit.json.
            min_readable = max(
                (out / "state.json").stat().st_size,
                (out / "inputs" / "segment-edit.json").stat().st_size,
            ) + 64
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", min_readable):
                with self.assertRaises(inputs_mod.InputError) as batch_ctx:
                    seg_mod.prepare_rewrite_prompts(req, scope="all")
            self.assertEqual(batch_ctx.exception.key, "invalid")
            self.assertEqual(batch_ctx.exception.values.get("field"), "prompt")
            self.assertFalse((out / "inputs" / "prompt-rewrite.json").exists())
            self.assertTrue((out / "inputs" / "segment-edit.json").exists())

            # Direct prepare_rewrite_segment check: prompt fits single-prompt cap alone, but prompt + baseline
            # exceeds _prompt_rewrite_json_max_bytes() -> rejects with invalid/prompt before unlinking segment-edit.json.
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", min_readable + 256):
                small_ok_prompt = "P" * max(1, seg_mod._single_segment_prompt_max_bytes() - 16)
                with self.assertRaises(inputs_mod.InputError) as single_ctx:
                    seg_mod.prepare_rewrite_segment(
                        req, 1, prompt=small_ok_prompt, prompt_format="source", prompt_version=pver, edited=True
                    )
            self.assertEqual(single_ctx.exception.key, "invalid")
            self.assertEqual(single_ctx.exception.values.get("field"), "prompt")
            self.assertFalse((out / "inputs" / "prompt-rewrite.json").exists())
            self.assertTrue((out / "inputs" / "segment-edit.json").exists())

    # Value: protects=Jobs._snapshot() and _compute_disk_summary() missing staged state.json guard parity with Jobs.delete() blocking duplicate paid resume; fails_when=vanished inputs/segment-<rev>/state.json with has_unsettled_tasks=True yields state_unreadable=False or allows POST /resume; why_new=prior tests only checked missing staged state on DELETE and prepare_downgrade, not snapshot/summary/resume; seam=none; no_claim=live provider generation
    def test_missing_staged_state_marks_snapshot_and_summary_unreadable_and_blocks_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "missing-staged"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "segment_revision": "revvanished1", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revvanished1", "applied": False, "prompt": "p", "prompt_format": "source"}),
                encoding="utf-8",
            )
            # Notice inputs/segment-revvanished1/state.json is intentionally absent while record recorded unsettled tasks.
            rec = {
                "id": "msstg1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "segment", "operation_id": "op-msstg1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            runner.records["msstg1"] = rec
            runner.save(rec)
            runner.invalidate_summary_cache("msstg1")

            snap = client.get("/api/jobs/msstg1?include_logs=0", headers=headers).get_json()
            self.assertTrue(snap["state_unreadable"])
            self.assertTrue(snap["has_unsettled_tasks"])

            listed = client.get("/api/bootstrap", headers=headers).get_json()["jobs"]
            summary = next(item for item in listed if item["id"] == "msstg1")
            self.assertTrue(summary["state_unreadable"])
            self.assertTrue(summary["has_unsettled_tasks"])

            with mock.patch.object(runner, "launch") as m_launch:
                res = client.post("/api/jobs/msstg1/resume", json={"operation_id": "op-msstg1"}, headers=headers)
            self.assertEqual(res.status_code, 400, res.get_data(as_text=True))
            m_launch.assert_not_called()

    # Value: protects=POSIX same-job recovery after cleanup_failed once orphan exits without self-flock deadlock, read-only _record_owns_live_process non-mutation, and closing lock when Jobs.run finally stop_child succeeds; fails_when=_acquire_job_posix_lock self-collides on server's retained _uncleaned_worker_locks handle (HTTP 400 alive) or Jobs.run retains lock despite local stop_child success; why_new=prior cleanup_failed tests called available() via another job before resuming or never tested same-job resume directly; seam=none; no_claim=Windows locking semantics (skipped on nt)
    @unittest.skipIf(os.name == "nt", "POSIX flock semantics only")
    def test_cleanup_failed_same_job_resume_unlocks_after_orphan_exits_and_run_finally_closes_lock(self):
        from workbench import inputs as inputs_mod
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "same-job-recover"
            (out / "inputs").mkdir(parents=True)
            req = {"kind": "one", "demo": True, "operation": "pipeline", "output_dir": str(out), "prompt": "p", "aspect": "9:16", "seconds": 5, "lang": "en"}
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            rec = {
                "id": "sjr1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "lang": "en", "operation": "pipeline", "operation_id": "op-sjr1",
                "cleanup_failed": True, "pid": 999999,
            }
            runner.records["sjr1"] = rec
            runner.save(rec)

            # 1. While orphan child is still alive, same-job resume must fail with 'alive' and retain lock.
            live_lock = jobs_mod._acquire_posix_worker_lock(out)
            live_child = mock.Mock(pid=999999)
            live_child.poll.return_value = None
            rs_live = jobs_mod.RunState("op-sjr1")
            with runner.lock:
                runner._finalize_run_locked("sjr1", rec, req, rs_live, live_child, True, worker_lock_handle=live_lock)
            self.assertIn("sjr1", runner._uncleaned_worker_locks)
            with self.assertRaises(inputs_mod.InputError) as ctx_alive:
                runner.resume("sjr1", {})
            self.assertEqual(ctx_alive.exception.key, "alive")
            self.assertIn("sjr1", runner._uncleaned_worker_locks)

            # 2. Once orphan exits, read-only probe (mutate_stale=False) releases our dead fd to probe worker.lock
            #    authoritatively while leaving record metadata (cleanup_failed/pid) unmutated on disk.
            live_child.poll.return_value = 0
            with mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False):
                owned_ro, _ = runner._record_owns_live_process(rec, mutate_stale=False)
                self.assertFalse(owned_ro)
                self.assertTrue(rec.get("cleanup_failed"))
                self.assertIn("pid", rec)

                # Re-attach a retained handle to exercise direct same-job resume reaping inside _acquire_job_posix_lock.
                runner._uncleaned_worker_locks["sjr1"] = jobs_mod._acquire_posix_worker_lock(out)
                # 3. Direct same-job resume (without calling available() first!) must reap the dead handle and succeed.
                with mock.patch.object(runner, "launch") as m_launch:
                    snap = runner.resume("sjr1", {})
            self.assertEqual(snap["status"], "queued")
            self.assertNotIn("sjr1", runner._uncleaned_worker_locks)
            m_launch.assert_called_once()
            # Drain any pending worker lock handed to mocked launch so test tempdir cleans up cleanly.
            leftover = runner._pending_worker_locks.pop("sjr1", None)
            if leftover is not None:
                leftover.close()

            # 4. In Jobs.run(), if run_state.cleanup_failed=True from _bg_stop but finally stop_child succeeds, lock must be closed.
            rec2 = {
                "id": "sjr2", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-sjr2",
            }
            runner.records["sjr2"] = rec2
            runner.save(rec2)
            rs2 = jobs_mod.RunState("op-sjr2")
            rs2.cleanup_failed = True
            rs2.cleanup_error = "earlier bg_stop timeout"
            runner._run_states["sjr2"] = rs2
            run_lock = jobs_mod._acquire_posix_worker_lock(out)
            fake_child = mock.Mock(pid=44444, stdout=None)
            fake_child.wait.return_value = 0
            with mock.patch.object(jobs_mod.subprocess, "Popen", return_value=fake_child), \
                 mock.patch.object(jobs_mod, "capture_process_identity", return_value=None), \
                 mock.patch.object(jobs_mod, "stop_posix_descendants_on_exit"), \
                 mock.patch.object(jobs_mod, "stop_child") as m_stop:
                runner.run(rec2, req, {}, run_state=rs2, worker_lock_handle=run_lock)
            m_stop.assert_called_once_with(fake_child)
            self.assertNotIn("sjr2", runner._uncleaned_worker_locks)
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")

    # Value: protects=applied inputs/segment-edit.json staying within SAFE_JSON_MAX_BYTES under large 2.8 MiB segment source prompts without 4x amplification bricking state_unreadable; fails_when=_regenerate embeds full active.state['segs'][index] (3x prompt copies) into applied segment-edit.json pushing it past 10 MiB; why_new=prior cap tests only validated initial segment-edit.json before worker execution; seam=none; no_claim=live video provider execution (mocks gen_segment and media.duration)
    def test_segment_regenerate_prompt_amplification_keeps_applied_segment_edit_readable(self):
        from h3ref import control, film as film_mod, media as media_mod
        from workbench import segments as seg_mod
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=2)
            out = root / "amp-seg"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            (out / "prompts").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#112233").save(out / "frames" / f"{key}.png")
            (out / "clips" / "seg1.mp4").write_bytes(b"old-clip")
            (out / "clips" / "seg1-last.jpg").write_bytes(b"old-tail")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "segment", "segment": 1,
                "frames": "shot", "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"file": str(out / "frames/s1-1.png")}, "s1-2": {"file": str(out / "frames/s1-2.png")}},
                "segs": {"0": {"zh": "orig", "h3": "h3 orig", "h3_source": "orig", "file": str(out / "clips/seg1.mp4"), "cny": 0.1}},
            }), encoding="utf-8")

            ctx0 = seg_mod.read_context(req)
            cards0 = seg_mod.view(req, [], ctx0)
            pver = cards0[0]["prompt_version"]
            cver = cards0[0]["version"]

            # Oversized >=2.8 MiB segment prompt is rejected upfront so 3x state persistence cannot lock out follow-ups.
            with self.assertRaises(Exception) as over_ctx:
                seg_mod.prepare_regeneration(req, 1, cver, prompt="A" * 2_800_000, prompt_format="source", prompt_version=pver)
            self.assertEqual(getattr(over_ctx.exception, "key", None), "invalid")

            # Accepted large prompt (1.5 MiB) stays within SAFE_JSON_MAX_BYTES in applied segment-edit.json
            # AND never locks out follow-up regenerate, rewrite_segment, or batch rewrite_prompts.
            big_source = "A" * 1_500_000
            rev = seg_mod.prepare_regeneration(req, 1, cver, prompt=big_source, prompt_format="source", prompt_version=pver)
            req["segment_revision"] = rev

            def _fake_gen(staged_job, _film_doc, segment, _pics, **_kw):
                idx = str(segment["idx"])
                clip_p = staged_job.dir / "clips" / f"seg{segment['idx'] + 1}.mp4"
                tail_p = staged_job.dir / "clips" / f"seg{segment['idx'] + 1}-last.jpg"
                clip_p.parent.mkdir(parents=True, exist_ok=True)
                clip_p.write_bytes(b"new-clip-bytes")
                tail_p.write_bytes(b"new-tail-bytes")
                staged_job.put("segs", idx, file=str(clip_p), cny=0.1)

            with mock.patch.object(rewrite, "rewrite", return_value="## Subject Definitions\nA\n## Summary\nB\n## Retention Analysis\nC\n## Detailed Description\nD\n## Overall Soundscape\nE\n## Non-Diegetic Music\nF"), \
                 mock.patch.object(film_mod, "gen_segment", side_effect=_fake_gen), \
                 mock.patch.object(film_mod, "stage_check"), \
                 mock.patch.object(media_mod, "duration", return_value=5.0):
                seg_mod.regenerate(req)

            se_path = out / "inputs" / "segment-edit.json"
            self.assertLessEqual(se_path.stat().st_size, control.SAFE_JSON_MAX_BYTES)
            parsed, unreadable = control.safe_read_json(se_path)
            self.assertFalse(unreadable)
            self.assertTrue(parsed["applied"])
            self.assertFalse(parsed["publishing"])
            self.assertEqual(set(parsed["active"].keys()), {"revision", "file"})
            ctx_after = seg_mod.read_context(req)
            self.assertFalse(ctx_after["state_unreadable"])

            # Follow-up regenerate, rewrite_segment, and batch rewrite_prompts must all succeed without lockout.
            cards1 = seg_mod.view(req, [], ctx_after)
            pver1 = cards1[0]["prompt_version"]
            cver1 = cards1[0]["version"]
            plan2 = seg_mod.regeneration_plan(req, 1, cver1, prompt="tiny prompt", prompt_format="source", prompt_version=pver1)
            self.assertEqual(plan2["prompt"], "tiny prompt")
            rw_single_rev = seg_mod.prepare_rewrite_segment(req, 1, prompt="tiny prompt", prompt_format="source", prompt_version=pver1, edited=True)
            self.assertTrue(rw_single_rev)
            rw_batch_rev = seg_mod.prepare_rewrite_prompts(req, scope="all")
            self.assertTrue(rw_batch_rev)

    # Value: protects=pre-mutation _validate_request_json_size across edit_frame, continue_film, start_video_operation, and resume so oversized request.json never commits partial disk mutations; fails_when=restart() raises InputError only after _commit_* has already written review.json, frame-edit.json, or unlinked pending files; why_new=prior tests only verified Jobs.create() request size cap, not pre-commit checks in restart callers; seam=none; no_claim=live worker launch
    def test_oversized_request_json_rejected_before_disk_mutations(self):
        from workbench import inputs as inputs_mod
        from workbench import jobs as jobs_mod
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app, client, headers = self._make_app(root)
            runner = app.extensions["jobs"]

            script = _sample_film(root, shots=2)
            out = root / "pre-mut-cap"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#445566").save(out / "frames" / f"{key}.png")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": True, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "pmcap1", "kind": "film", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-pmcap1",
            }
            runner.records["pmcap1"] = rec
            runner.save(rec)
            snap = runner.snapshot("pmcap1", include_logs=False)
            rev_ver = snap["review"]["version"]

            def _reject_req(_req):
                raise inputs_mod.InputError("invalid", field="request", value="99999999", reason="number", low=0, high=10)

            with mock.patch.object(jobs_mod, "_validate_request_json_size", side_effect=_reject_req):
                # 1. edit_frame must reject before writing frame-edit.json
                with self.assertRaises(inputs_mod.InputError):
                    runner.edit_frame("pmcap1", "s1-1", "new prompt", {}, character_reference_paths=None)
                self.assertFalse((out / "inputs" / "frame-edit.json").exists())

                # 2. continue_film must reject before writing review.json confirmation
                with self.assertRaises(inputs_mod.InputError):
                    runner.continue_film("pmcap1", {}, confirmation={"approved": True, "review_version": rev_ver})
                self.assertFalse((out / "inputs" / "review.json").exists())

                # 3. resume must reject before unlinking pending frame-edit.json
                rec.update(status="paused", operation="frames")
                runner.save(rec)
                fe_path = out / "inputs" / "frame-edit.json"
                fe_path.write_text(json.dumps({"key": "s1-1", "prompt": "keep me", "applied": False}), encoding="utf-8")
                with self.assertRaises(inputs_mod.InputError):
                    runner.resume("pmcap1", {})
                self.assertTrue(fe_path.exists())
                fe_path.unlink()

                # 4. start_video_operation (rewrite_prompts) must reject before writing prompt-rewrite.json
                rec.update(status="succeeded", operation="pipeline")
                runner.save(rec)
                (out / "inputs" / "review.json").write_text(
                    json.dumps({"confirmed_version": rev_ver, "dirty_segments": []}), encoding="utf-8"
                )
                with self.assertRaises(inputs_mod.InputError):
                    runner.start_video_operation("pmcap1", "rewrite_prompts", {}, scope="all")
                self.assertFalse((out / "inputs" / "prompt-rewrite.json").exists())


class ShipPass2CriticalBlockersRegressionsTest(unittest.TestCase):
    """Regressions for Step 9 Pass 2 blocking security and red-team findings."""

    # Value: protects=cleanup_failed resolution in Jobs.__init__ and _record_owns_live_process preserving has_unsettled_tasks/state_unreadable across _persist_settled_summary_fields so missing state/staged-state files still block unforced DELETE and resume; fails_when=popping has_unsettled_tasks/state_unreadable before _persist_settled_summary_fields wipes both flags to False and permits unforced DELETE/resume when state files vanished; why_new=prior tests never combined cleanup_failed resolution with vanished state.json or staged state.json; seam=none; no_claim=live OS process crash
    def test_cleanup_failed_resolution_preserves_missing_expected_state_guard(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)

            # Case 1: Startup recovery (Jobs.__init__) resolves cleanup_failed when staged state.json vanished.
            out_boot = root / "boot-missing-staged"
            (out_boot / "inputs").mkdir(parents=True)
            (out_boot / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_boot / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revcf1", "applied": False, "prompt": "p", "prompt_format": "source"}),
                encoding="utf-8",
            )
            boot_rec = {
                "id": "cfboot1", "kind": "film", "demo": False, "output_dir": str(out_boot),
                "created_at": "2026-12-01T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "lang": "en", "operation": "segment", "operation_id": "op-cfboot1",
                "cleanup_failed": True, "pid": 999998, "has_unsettled_tasks": True, "state_unreadable": False,
            }
            (storage / "jobs" / "cfboot1.json").write_text(json.dumps(boot_rec), encoding="utf-8")

            with mock.patch.object(jobs_mod, "worker_locked", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False):
                runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)
            self.assertFalse(runner.records["cfboot1"]["cleanup_failed"])
            self.assertTrue(runner.records["cfboot1"]["state_unreadable"])
            self.assertTrue(runner.records["cfboot1"]["has_unsettled_tasks"])
            with self.assertRaises(jobs_mod.DeleteBlockedError) as del_ctx:
                runner.delete("cfboot1", force=False, acknowledge_unsettled=False)
            self.assertTrue(any(b.get("state") == "state_missing" for b in del_ctx.exception.blocking_items))

            # Case 2: Live _record_owns_live_process(mutate_stale=True) via delete() with vanished root state.json.
            out_live = root / "live-missing-root-state"
            (out_live / "inputs").mkdir(parents=True)
            live_rec = {
                "id": "cflive1", "kind": "film", "demo": False, "output_dir": str(out_live),
                "created_at": "2026-12-01T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "lang": "en", "operation": "pipeline", "operation_id": "op-cflive1",
                "cleanup_failed": True, "pid": 999997, "has_unsettled_tasks": True, "state_unreadable": False,
            }
            runner.records["cflive1"] = live_rec
            runner.save(live_rec)
            with mock.patch.object(jobs_mod, "worker_locked", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False):
                with self.assertRaises(jobs_mod.DeleteBlockedError) as del_ctx2:
                    runner.delete("cflive1", force=False, acknowledge_unsettled=False)
            self.assertTrue(any(b.get("state") == "state_missing" for b in del_ctx2.exception.blocking_items))
            self.assertTrue(runner.records["cflive1"]["state_unreadable"])
            self.assertTrue(runner.records["cflive1"]["has_unsettled_tasks"])

    # Value: protects=has_active_work() and has_active_video_work() detecting a surviving detached POSIX descendant holding inherited worker.lock after leader exits; fails_when=_record_owns_live_process(mutate_stale=False) skips probe_worker_lock via dead_self_uncleaned_lock and lets /api/runtime/stop tear down an active GPU runtime; why_new=prior tests never spawned a detached start_new_session grandchild inheriting worker.lock alongside _uncleaned_worker_locks; seam=none; no_claim=Windows Job Object semantics (POSIX-only)
    @unittest.skipIf(os.name == "nt", "POSIX flock & setsid semantics only")
    def test_has_active_work_still_probes_worker_lock_when_detached_descendant_survives(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "detached-grandchild"
            (out / "inputs").mkdir(parents=True)
            lh = jobs_mod._acquire_posix_worker_lock(out)
            pid_file = root / "grandchild.pid"
            # Leader spawns a detached grandchild inheriting the locked fd, writes grandchild PID, then exits immediately.
            leader_code = (
                "import os, subprocess, sys; "
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                f"start_new_session=True, pass_fds=({lh.fileno()},)); "
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))"
            )
            leader = subprocess.Popen([sys.executable, "-c", leader_code], pass_fds=(lh.fileno(),))
            leader.wait(timeout=10)
            gc_pid = int(pid_file.read_text(encoding="utf-8").strip())
            try:
                rec = {
                    "id": "dg1", "kind": "film", "demo": False, "output_dir": str(out),
                    "created_at": "2026-12-01T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                    "lang": "en", "operation": "pipeline", "operation_id": "op-dg1",
                    "cleanup_failed": True, "pid": leader.pid,
                }
                runner.records["dg1"] = rec
                runner._uncleaned_children["dg1"] = leader
                runner._uncleaned_worker_locks["dg1"] = lh
                # Leader has exited (poll()==0), yet detached grandchild still holds worker.lock -> must report active!
                self.assertTrue(runner.has_active_work())
                self.assertTrue(runner.has_active_video_work())
                # Record on disk/memory stays unmutated by read-only probes.
                self.assertTrue(rec.get("cleanup_failed"))
            finally:
                try:
                    os.kill(gc_pid, 9)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and jobs_mod.probe_worker_lock(out) == "held":
                    time.sleep(0.02)
            self.assertFalse(runner.has_active_work())
            self.assertFalse(runner.has_active_video_work())

    # Value: protects=edit_frame single-frame prompt cap (preventing moderation-recovery deadlock) and aggregate projected state.json / demo-frames.json budgets across frame and segment edits; fails_when=a 5.3 MiB frame edit passes and locks out follow-up edits, demo-frames.json overflows 10 MiB, or cumulative edits push state.json past effective_state_json_max_bytes(); why_new=prior tests checked only individual edit file size without aggregate state.json/demo-frames.json budgets or frame moderation 2x amplification; seam=none; no_claim=live Apimart/RunningHub generation
    def test_frame_and_multi_item_edits_cannot_lock_out_or_brick_state_json(self):
        from h3ref import control
        from workbench import inputs as inputs_mod
        from workbench import jobs as jobs_mod
        from workbench import segments as seg_mod
        from workbench import storyboard as sb_mod
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            script = _sample_film(root, shots=2)
            out = root / "frame-budget"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#556677").save(out / "frames" / f"{key}.png")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": True, "operation": "pipeline", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "fbud1", "kind": "film", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-fbud1",
            }
            runner.records["fbud1"] = rec
            runner.save(rec)

            # 1. Single frame prompt > _single_frame_prompt_max_bytes() (e.g. 5.3 MiB) is rejected upfront.
            with self.assertRaises(inputs_mod.InputError) as over_fr:
                runner.edit_frame("fbud1", "s1-1", "F" * 5_300_000, {}, character_reference_paths=None)
            self.assertEqual(over_fr.exception.key, "invalid")
            self.assertEqual(over_fr.exception.values.get("field"), "prompt")
            self.assertFalse((out / "inputs" / "frame-edit.json").exists())

            # 2. Accepted 2.0 MiB prompt + moderation failure (saving both prompt & failed_prompt)
            #    still allows follow-up recovery edit without locking out frame-edit.json!
            (out / "inputs" / "demo-frames.json").write_text(
                json.dumps({"frames": {"s1-1": {"prompt": "P" * 2_000_000, "failed_prompt": "Q" * 2_000_000, "moderation_error": "policy", "error": "mod"}}}),
                encoding="utf-8",
            )
            with mock.patch.object(runner, "launch") as m_launch:
                snap_recov = runner.edit_frame("fbud1", "s1-1", "tiny recovery prompt", {}, character_reference_paths=None)
            self.assertEqual(snap_recov["status"], "queued")
            m_launch.assert_called_once()
            leftover = runner._pending_worker_locks.pop("fbud1", None)
            if leftover is not None:
                leftover.close()
            rec.update(status="succeeded", operation="pipeline")
            runner.save(rec)
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "inputs" / "frame-edit.json").unlink(missing_ok=True)

            # 3. Demo mode aggregate demo-frames.json cap: if demo-frames.json is near SAFE_JSON_MAX_BYTES,
            #    a 2.0 MiB edit on s1-2 must be rejected BEFORE mutating frame-edit.json.
            (out / "inputs" / "demo-frames.json").write_text(
                json.dumps({"frames": {"s1-1": {"prompt": "D" * 9_000_000}}}), encoding="utf-8"
            )
            with self.assertRaises(inputs_mod.InputError) as demo_agg:
                runner.edit_frame("fbud1", "s1-2", "E" * 2_000_000, {}, character_reference_paths=None)
            self.assertEqual(demo_agg.exception.key, "invalid")
            self.assertEqual(demo_agg.exception.values.get("field"), "prompt")
            self.assertFalse((out / "inputs" / "frame-edit.json").exists())

            # 4. Non-demo aggregate state.json cap: patch effective_state_json_max_bytes small enough that
            #    cur state.json + new frame/segment prompt delta exceeds budget, verifying rejection upfront.
            (out / "inputs" / "demo-frames.json").unlink(missing_ok=True)
            req_live = {**req, "demo": False}
            (out / "inputs" / "request.json").write_text(json.dumps(req_live), encoding="utf-8")
            rec.update(demo=False, status="succeeded", operation="pipeline")
            runner.save(rec)
            st_size = (out / "state.json").stat().st_size
            with mock.patch.object(control, "effective_state_json_max_bytes", return_value=st_size + 1024):
                with self.assertRaises(inputs_mod.InputError) as live_fr_agg:
                    runner.edit_frame("fbud1", "s1-1", "G" * 2048, {"APIMART_API_KEY": "sk-test"}, character_reference_paths=None)
            self.assertEqual(live_fr_agg.exception.key, "invalid")
            self.assertEqual(live_fr_agg.exception.values.get("field"), "prompt")
            self.assertFalse((out / "inputs" / "frame-edit.json").exists())

            # Segment aggregate state.json check via regeneration_plan also rejects when state.json would overflow.
            (out / "clips").mkdir(parents=True, exist_ok=True)
            (out / "clips" / "seg1.mp4").write_bytes(b"clip")
            (out / "state.json").write_text(
                json.dumps({"frames": {}, "segs": {"0": {"zh": "ok", "h3": "h3", "h3_source": "ok", "file": str(out / "clips/seg1.mp4")}}}),
                encoding="utf-8",
            )
            ctx_seg = seg_mod.read_context(req_live)
            card0 = seg_mod.view(req_live, [], ctx_seg)[0]
            st_size_seg = (out / "state.json").stat().st_size
            with mock.patch.object(control, "effective_state_json_max_bytes", return_value=st_size_seg + 1024):
                with self.assertRaises(inputs_mod.InputError) as seg_agg:
                    seg_mod.regeneration_plan(
                        req_live, 1, card0["version"],
                        prompt="S" * 512, prompt_format="source", prompt_version=card0["prompt_version"],
                    )
            self.assertEqual(seg_agg.exception.key, "invalid")
            self.assertEqual(seg_agg.exception.values.get("field"), "prompt")


class ShipPass3BlockersAndStateMatrixRegressionsTest(unittest.TestCase):
    """Regression coverage for Pass 3 read-only review + Step 11 Codex/adversarial blockers and state-matrix cells."""

    # Value: protects=storyboard.plan/character_references/view, server.character_reference/frame_reference, and segments.assembly_status against symlinked/FIFO inputs/film.json and symlinked inputs/ dirs; fails_when=symlinked film.json leaks local images with state_unreadable=False, FIFO film.json deadlocks Jobs.lock, or symlinked inputs/ is followed by assembly_status/frame-edit; why_new=prior tests never replaced inputs/film.json with a symlink or FIFO or symlinked inputs/ for assembly_status; seam=none; no_claim=Windows named pipes (FIFO subtest POSIX-only)
    @unittest.skipIf(os.name == "nt", "POSIX symlink/FIFO confinement semantics")
    def test_film_json_symlink_and_fifo_fail_closed_without_deadlocking_jobs_lock(self):
        from PIL import Image
        from workbench import inputs as inputs_mod
        from workbench import jobs as jobs_mod
        from workbench import segments as seg_mod
        from workbench import server as srv_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = srv_mod.create_app(storage=root / ".workbench", env_path=root / ".env")
            runner = app.extensions["jobs"]
            self.addCleanup(runner.close)
            client = app.test_client()
            host = {"Host": "127.0.0.1:7860"}

            secret_img = root / "secret.png"
            Image.new("RGB", (32, 32), "#ff0000").save(secret_img)
            ext_film = root / "external-film.json"
            ext_script = _sample_film(root, shots=1)
            ext_script["cast"] = [{"name": "Secret", "look": "red", "picture": str(secret_img)}]
            ext_film.write_text(json.dumps(ext_script), encoding="utf-8")

            out = root / "job-sym-film"
            (out / "inputs").mkdir(parents=True)
            req = {
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": _sample_film(root, shots=1), "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out / "inputs" / "film.json").symlink_to(ext_film)
            rec = {
                "id": "symfilm1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-sf1",
            }
            runner.records["symfilm1"] = rec
            runner.save(rec)

            snap = runner.snapshot("symfilm1", include_logs=False)
            self.assertTrue(snap["state_unreadable"])
            self.assertFalse(snap["can_resume_video"])
            r_char = client.get("/api/jobs/symfilm1/characters/0", headers=host)
            self.assertEqual(r_char.status_code, 400)
            r_ref = client.get("/api/jobs/symfilm1/frames/s1-1/references/0", headers=host)
            self.assertEqual(r_ref.status_code, 400)

            # FIFO at inputs/film.json must fail closed immediately without deadlocking runner.lock.
            (out / "inputs" / "film.json").unlink()
            os.mkfifo(out / "inputs" / "film.json")
            with self.assertRaises(inputs_mod.InputError):
                runner.resume("symfilm1", {"APIMART_API_KEY": "sk-test"})
            self.assertTrue(runner.lock.acquire(blocking=False))
            runner.lock.release()

            # Symlinked inputs/ directory marks assembly_status state_unreadable=True.
            out_asm = root / "job-sym-inputs"
            out_asm.mkdir()
            real_inputs = root / "external-inputs"
            real_inputs.mkdir()
            (real_inputs / "assembly.json").write_text(json.dumps({"version": "abc"}), encoding="utf-8")
            (out_asm / "inputs").symlink_to(real_inputs)
            ctx = {"state_unreadable": False, "pending": {}, "records": {}, "file_versions": {}}
            seg_mod.assembly_status({"output_dir": str(out_asm), "film": ext_script}, context=ctx)
            self.assertTrue(ctx["state_unreadable"])

    # Value: protects=Jobs.artifacts() permission-error detection on chmod 000 frames/clips dirs, TOCTOU file_version reuse, and _snapshot clearing all mutating capability flags when state_unreadable=True; fails_when=chmod 000 frames/ returns state_unreadable=False and allows /resume or leaves can_assemble/can_rewrite_prompts/can_resume_frames/editable True, or unlinked clip crashes artifacts() with FileNotFoundError; why_new=prior tests only checked missing/symlinked frames dirs, never chmod 000 or TOCTOU unlink in Jobs.artifacts(); seam=none; no_claim=Windows NTFS ACLs (POSIX chmod only)
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root chmod 000 test")
    def test_artifacts_chmod_000_marks_state_unreadable_and_handles_missing_stat_toctou(self):
        from PIL import Image
        from workbench import inputs as inputs_mod
        from workbench import jobs as jobs_mod
        from workbench import segments as seg_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "chmod-frames"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            req = {
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            Image.new("RGB", (32, 32), "#112233").save(out / "frames" / "s1-1.png")
            (out / "clips" / "seg1.mp4").write_bytes(b"mp4")
            rec = {
                "id": "chmfr1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-chm1",
            }
            runner.records["chmfr1"] = rec
            runner.save(rec)

            # 1. chmod 000 on out/frames sets state_unreadable=True, clears capability flags, and blocks resume().
            os.chmod(out / "frames", 0o000)
            try:
                snap = runner.snapshot("chmfr1", include_logs=False)
                self.assertTrue(snap["state_unreadable"])
                self.assertFalse(snap["can_resume_frames"])
                self.assertFalse(snap["can_resume_pipeline"])
                self.assertFalse(snap["can_resume_video"])
                self.assertFalse(snap["can_assemble"])
                self.assertFalse(snap["can_rewrite_prompts"])
                self.assertTrue(all(not c.get("editable") for c in snap["storyboard"]))
                self.assertTrue(all(not c.get("editable") for c in snap["segments"]))
                with self.assertRaises(inputs_mod.InputError):
                    runner.resume("chmfr1", {"APIMART_API_KEY": "sk-test"})
            finally:
                os.chmod(out / "frames", 0o755)

            # 2. TOCTOU unlink between visible_file and stat must skip cleanly via file_version returning None.
            with mock.patch.object(seg_mod, "file_version", return_value=None):
                ctx = seg_mod.read_context(req)
                arts = runner.artifacts(rec, context=ctx)
            self.assertEqual(arts, [])

    # Value: protects=Jobs.__init__ against FIFO/symlink/mismatched/unwritable <storage>/jobs/*.json, crash recovery with missing state.json preserving fail-closed state_unreadable=True, and _compute_disk_summary missing output_dir alignment; fails_when=FIFO hangs startup, symlinked active job crashes startup, crashed paid job without state.json becomes deletable without force+ack, or missing output_dir with has_unsettled_tasks=True reports state_unreadable=False; why_new=prior tests never placed a FIFO or symlinked active record in storage/jobs/ or crashed a paid worker with missing state.json; seam=none; no_claim=Windows named pipes (FIFO subtest POSIX-only)
    @unittest.skipIf(os.name == "nt", "POSIX FIFO/symlink startup metadata test")
    def test_jobs_init_skips_bad_metadata_and_recovers_missing_state_fail_closed(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)

            # Bad entries: FIFO, symlink to active job, stem mismatch, non-string output_dir.
            os.mkfifo(storage / "jobs" / "fifo1.json")
            ext_active = root / "ext-active.json"
            ext_active.write_text(json.dumps({
                "id": "sym1", "kind": "one", "demo": False, "status": "running", "output_dir": str(root / "o-sym"),
            }), encoding="utf-8")
            (storage / "jobs" / "sym1.json").symlink_to(ext_active)
            (storage / "jobs" / "wrongstem.json").write_text(json.dumps({
                "id": "realid1", "kind": "one", "demo": True, "status": "succeeded", "output_dir": str(root / "o-mis"),
            }), encoding="utf-8")
            (storage / "jobs" / "badout1.json").write_text(json.dumps({
                "id": "badout1", "kind": "one", "demo": True, "status": "succeeded", "output_dir": 12345,
            }), encoding="utf-8")

            # Crashed paid worker whose output_dir exists but state.json is missing.
            out_crash = root / "crashed-no-state"
            (out_crash / "inputs").mkdir(parents=True)
            (storage / "jobs" / "crashmiss1.json").write_text(json.dumps({
                "id": "crashmiss1", "kind": "one", "demo": False, "status": "running",
                "output_dir": str(out_crash), "operation": "pipeline", "operation_id": "op-cm1",
            }), encoding="utf-8")

            runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)
            self.assertNotIn("fifo1", runner.records)
            self.assertNotIn("sym1", runner.records)
            self.assertNotIn("realid1", runner.records)
            self.assertNotIn("badout1", runner.records)

            cm = runner.records["crashmiss1"]
            self.assertEqual(cm["status"], "interrupted")
            self.assertTrue(cm["state_unreadable"])
            with self.assertRaises(jobs_mod.DeleteBlockedError) as del_err:
                runner.delete("crashmiss1")
            self.assertTrue(del_err.exception.state_unreadable)
            self.assertTrue(any(b.get("state") == "state_missing" for b in del_err.exception.blocking_items))

            # _compute_disk_summary when output_dir is missing + has_unsettled_tasks=True + state_unreadable=False.
            missing_rec = {
                "id": "missdir1", "kind": "one", "demo": False, "status": "stopped",
                "output_dir": str(root / "never-existed"),
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            disk_sum = runner._compute_disk_summary(missing_rec)
            self.assertTrue(disk_sum["state_unreadable"])
            self.assertTrue(disk_sum["has_unsettled_tasks"])

    # Value: protects=Jobs.restart() post-launch PermissionError fallback on chmod 000 .log and Jobs.continue_film()/start_video_operation() skipping log reads on symlinked .log; fails_when=resume() launches paid worker then crashes with PermissionError HTTP 500 or continue_film/start_video_operation fail with JobLogUnsafeError on symlinked .log; why_new=prior log tests only checked pause/stop and snapshot, never restart() chmod 000 OSError or continue_film/start_video_operation symlink .log; seam=none; no_claim=Windows ACL semantics (POSIX chmod/symlink only)
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root chmod/symlink log test")
    def test_unreadable_log_does_not_500_after_launch_and_video_ops_skip_logs(self):
        from PIL import Image
        from workbench import jobs as jobs_mod
        from workbench import storyboard as sb_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)
            out = root / "log-resilient"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            Image.new("RGB", (32, 32), "#224466").save(out / "frames" / "s1-1.png")
            (out / "clips" / "seg1.mp4").write_bytes(b"mp4")
            req = {
                "kind": "film", "demo": True, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec = {
                "id": "logres1", "kind": "film", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-lr1",
            }
            runner.records["logres1"] = rec
            runner.save(rec)
            log_file = storage / "jobs" / "logres1.log"
            log_file.write_text("old log\n", encoding="utf-8")

            # 1. chmod 000 .log must NOT turn post-launch restart() into PermissionError.
            os.chmod(log_file, 0o000)
            try:
                with mock.patch.object(runner, "launch") as m_launch:
                    res = runner.resume("logres1", {})
                self.assertEqual(res["status"], "queued")
                m_launch.assert_called_once()
                leftover = runner._pending_worker_locks.pop("logres1", None)
                if leftover is not None:
                    leftover.close()
            finally:
                os.chmod(log_file, 0o644)

            # 2. Symlinked .log must NOT block continue_film() or start_video_operation('assemble').
            decoy = root / "decoy.log"
            decoy.write_text("decoy", encoding="utf-8")
            log_file.unlink()
            log_file.symlink_to(decoy)
            rec.update(status="succeeded", operation="frames")
            runner.save(rec)
            snap_rev = runner.snapshot("logres1", include_logs=False)
            ver = snap_rev["review"]["version"]
            with mock.patch.object(runner, "launch") as m_launch:
                res_cont = runner.continue_film("logres1", {}, {"approved": True, "review_version": ver})
            self.assertEqual(res_cont["operation"], "pipeline")
            m_launch.assert_called_once()
            leftover = runner._pending_worker_locks.pop("logres1", None)
            if leftover is not None:
                leftover.close()

            rec.update(status="succeeded", operation="pipeline")
            runner.save(rec)
            asm_ver = runner.snapshot("logres1", include_logs=False)["assembly"]["version"]
            with mock.patch.object(runner, "launch") as m_launch:
                res_asm = runner.start_video_operation("logres1", "assemble", {}, version=asm_ver)
            self.assertEqual(res_asm["operation"], "assemble")
            m_launch.assert_called_once()
            leftover = runner._pending_worker_locks.pop("logres1", None)
            if leftover is not None:
                leftover.close()

    # Value: protects=Jobs.create() request.json headroom reservation for lifecycle/retrieve_only flags, demo-frames.json 10 MiB creation cap, and dynamic control.safe_read_json() SAFE_JSON_MAX_BYTES lookup; fails_when=near-cap Jobs.create() locks out retrieve_only/continue_film, 100-shot demo with 110 KiB look passes create() then overflows 10 MiB demo-frames.json, or safe_read_json ignores patched SAFE_JSON_MAX_BYTES; why_new=prior size tests only checked exact SAFE_JSON_MAX_BYTES and 64 MiB state.json, never create() headroom or demo-frames.json 10 MiB mismatch; seam=none; no_claim=live worker execution
    def test_create_reserves_request_headroom_demo_frames_cap_and_dynamic_safe_read_cap(self):
        from h3ref import control
        from workbench import inputs as inputs_mod
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            # 1. control.safe_read_json dynamically honors patched control.SAFE_JSON_MAX_BYTES.
            sample_json = root / "dyn-cap.json"
            sample_json.write_text(json.dumps({"k": "x" * 300}), encoding="utf-8")
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 128):
                parsed, bad = control.safe_read_json(sample_json)
            self.assertIsNone(parsed)
            self.assertTrue(bad)

            # 2. Jobs.create() reserves headroom below SAFE_JSON_MAX_BYTES so lifecycle flags never overflow.
            with mock.patch.object(control, "SAFE_JSON_MAX_BYTES", 4096):
                # _edit_json_max_bytes() reserves 256 bytes (4096 // 16) -> cap 3840 bytes; 3900-byte payload rejected.
                near_cap = {
                    "kind": "one", "demo": True, "prompt": "A" * 3650,
                    "seconds": 5, "aspect": "9:16", "images": [],
                    "output_dir": str(root / "near-cap"),
                }
                with self.assertRaises(inputs_mod.InputError) as create_err:
                    runner.create(near_cap, {}, "en")
                self.assertEqual(create_err.exception.key, "invalid")
                self.assertEqual(create_err.exception.values.get("field"), "request")

            # 3. Demo film whose projected demo-frames.json exceeds 10 MiB (100 shots x 110 KiB look) is rejected at create().
            big_demo_film = {
                "title": "Demo Overflow", "aspect": "9:16", "look": "L" * 110_000,
                "setting": "room", "speech": "", "board": None, "cast": [],
                "shots": [{"start": 0, "end": 1, "camera": "wide", "action": f"shot {i}", "line": ""} for i in range(100)],
            }
            with self.assertRaises(inputs_mod.InputError) as demo_err:
                runner.create({
                    "kind": "film", "demo": True, "frames": "shot",
                    "film": big_demo_film, "output_dir": str(root / "demo-overflow"),
                }, {}, "en")
            self.assertEqual(demo_err.exception.key, "invalid")
            self.assertEqual(demo_err.exception.values.get("field"), "request")

    # Value: protects=RunningHub submit_with_retry and APIMart frames.draw pause checks AFTER JSON serialization and immediately before HTTP transport open_fn; fails_when=a pause arriving during workflow/body serialization still dispatches a paid HTTP request or fails to roll back submission_unknown; why_new=prior pause tests set pause=True before calling submit_with_retry/draw, never flipping pause during json.dumps serialization; seam=none; no_claim=kernel TCP send cancellation after socket.connect
    def test_pause_during_serialization_aborts_runninghub_and_apimart_before_http_send(self):
        from h3ref import config, control, frames, http, rh

        # 1. RunningHub: pause flips while serializing workflow JSON -> JobPaused, rollback [True, False], zero HTTP open.
        paused_rh = {"flag": False}
        recorded_rh = []
        orig_dumps = rh.json.dumps

        def dumps_and_pause(obj, *args, **kwargs):
            out = orig_dumps(obj, *args, **kwargs)
            paused_rh["flag"] = True
            return out

        with mock.patch.object(config, "rh_key", return_value="rh-test-key"), \
             mock.patch.object(rh.json, "dumps", side_effect=dumps_and_pause), \
             mock.patch.object(http, "_open_fn", side_effect=AssertionError("must not open HTTP transport")):
            with self.assertRaises(control.JobPaused):
                rh.submit_with_retry(
                    {"1": {"inputs": {}}}, log=lambda *_: None,
                    record_submission=recorded_rh.append,
                    should_pause=lambda: paused_rh["flag"],
                )
        self.assertEqual(recorded_rh, [True, False])

        # 2. APIMart frames.draw: pause flips while serializing HTTP request body -> JobPaused, submission_unknown rolled back, zero HTTP send.
        paused_am = {"flag": False}
        rec_updates = []
        orig_http_dumps = http.json.dumps

        def http_dumps_and_pause(obj, *args, **kwargs):
            out = orig_http_dumps(obj, *args, **kwargs)
            paused_am["flag"] = True
            return out

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(config, "apimart_key", return_value="am-test-key"), \
                 mock.patch.object(http.json, "dumps", side_effect=http_dumps_and_pause), \
                 mock.patch.object(http, "_open_fn", return_value=mock.Mock(side_effect=AssertionError("must not send HTTP"))):
                with self.assertRaises(control.JobPaused):
                    frames.draw(
                        "prompt", [], "9:16", Path(tmp) / "f.png",
                        record=lambda **kw: rec_updates.append(kw),
                        should_pause=lambda: paused_am["flag"],
                    )
        self.assertEqual(rec_updates, [{"submission_unknown": True}, {"submission_unknown": False}])

    # Value: protects=Jobs.delete() holding exclusive POSIX worker.lock across unsettled_tasks scan and metadata unlink to prevent concurrent CLI resume race; fails_when=delete() drops worker.lock before scanning/deleting so a CLI acquires the lock mid-delete; why_new=prior delete tests only checked locked-before-delete, never verifying worker.lock stays exclusively held during unsettled_tasks() and is released afterwards; seam=none; no_claim=Windows lock semantics (POSIX flock only)
    @unittest.skipIf(os.name == "nt", "POSIX flock race-exclusion test")
    def test_delete_holds_posix_worker_lock_across_scan_and_unlink(self):
        import fcntl
        from h3ref import control
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            out = root / "del-lock-job"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            rec = {
                "id": "dellock1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-01T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-dl1",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            runner.records["dellock1"] = rec
            runner.save(rec)

            observed = {"locked_during_scan": False}
            orig_unsettled = jobs_mod.unsettled_tasks

            def spy_unsettled(out_dir, kind):
                fd = control.open_safe_posix_worker_lock(out_dir, create=False)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        observed["locked_during_scan"] = True
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
                return orig_unsettled(out_dir, kind)

            with mock.patch.object(jobs_mod, "unsettled_tasks", side_effect=spy_unsettled):
                res = runner.delete("dellock1")
            self.assertEqual(res, {"deleted": True, "id": "dellock1"})
            self.assertTrue(observed["locked_during_scan"])
            # Lock must be released once delete completes.
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")

    # Value: protects=_linux_pgid_only_zombies/_posix_group_alive against zombie-only Linux process groups locking Workbench and control.open_safe_posix_worker_lock O_RDWR opening for Linux NFS LOCK_EX with O_RDONLY fallback; fails_when=zombie pgid stays alive forever or read-only open breaks NFS flock or EACCES read-only lock file fails probe; why_new=prior tests never exercised zombie-only /proc stat groups or O_RDWR->O_RDONLY fallback on open_safe_posix_worker_lock; seam=none; no_claim=real NFS kernel mount (unit test of open flags + /proc parser)
    @unittest.skipIf(os.name == "nt", "POSIX /proc and open_safe_posix_worker_lock test")
    def test_linux_pgid_only_zombies_and_nfs_rw_worker_lock_probe(self):
        import fcntl
        from h3ref import control
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Synthetic /proc tree with only zombie members in pgid 5555 -> True; add sleeping member -> False.
            proc_dir = root / "proc"
            (proc_dir / "5555").mkdir(parents=True)
            (proc_dir / "5556").mkdir(parents=True)
            (proc_dir / "5555" / "stat").write_text("5555 (python) Z 1 5555 5555 0 -1\n", encoding="utf-8")
            (proc_dir / "5556" / "stat").write_text("5556 (ffmpeg) Z 1 5555 5555 0 -1\n", encoding="utf-8")
            self.assertTrue(jobs_mod._linux_pgid_only_zombies(5555, proc_root=proc_dir))
            (proc_dir / "5557").mkdir(parents=True)
            (proc_dir / "5557" / "stat").write_text("5557 (ffmpeg) S 1 5555 5555 0 -1\n", encoding="utf-8")
            self.assertFalse(jobs_mod._linux_pgid_only_zombies(5555, proc_root=proc_dir))

            with mock.patch.object(jobs_mod.os, "killpg", return_value=None), \
                 mock.patch.object(jobs_mod, "_linux_pgid_only_zombies", return_value=True):
                self.assertFalse(jobs_mod._posix_group_alive(5555))

            # 2. open_safe_posix_worker_lock(create=False) opens O_RDWR on writable lock file (NFS-safe) and falls back to O_RDONLY on 0o444.
            out = root / "nfs-job"
            (out / "inputs").mkdir(parents=True)
            lock_f = out / "inputs" / "worker.lock"
            lock_f.write_bytes(b"")
            fd_rw = control.open_safe_posix_worker_lock(out, create=False)
            try:
                mode_flags = fcntl.fcntl(fd_rw, fcntl.F_GETFL)
                self.assertEqual(mode_flags & os.O_RDWR, os.O_RDWR)
            finally:
                os.close(fd_rw)

            if not (hasattr(os, "geteuid") and os.geteuid() == 0):
                os.chmod(lock_f, 0o444)
                try:
                    fd_ro = control.open_safe_posix_worker_lock(out, create=False)
                    try:
                        self.assertGreaterEqual(fd_ro, 0)
                    finally:
                        os.close(fd_ro)
                finally:
                    os.chmod(lock_f, 0o600)

    # Value: protects=ColabRuntime.stop("primary") enforcing STATUS_LOG_SLOT_MAX_BYTES 128 KiB log cap and server.ensure_video_runtime() merging vcfg['comfyui_urls'] when vcfg_invalid+drain_only+needs_pool_url; fails_when=stop() returns >128 KiB unbounded logs per slot or vcfg_invalid drain_only falsely raises comfy_offline despite valid COMFYUI_URL; why_new=prior Colab log-cap tests only exercised status() and prior vcfg_invalid drain tests broke COMFYUI_URL instead of COMFYUI_PRESET; seam=none; no_claim=live Colab VM or ComfyUI network
    def test_colab_stop_primary_bounds_logs_and_vcfg_invalid_drain_merges_pool(self):
        from h3ref import colab_runtime
        from workbench import server as srv_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = colab_runtime.ColabRuntimeManager(root / "colab")
            # Fill primary logs with ~400 KiB of lines.
            for i in range(40):
                rt._append_log(f"line-{i:02d}-" + ("X" * 10_000), slot="primary")
            with mock.patch.object(rt, "_query_sessions", return_value={"named": [], "orphans": [], "ok": True, "auth_required": False}), \
                 mock.patch.object(colab_runtime, "find_colab_bin", return_value="/usr/bin/true"), \
                 mock.patch.object(rt, "_run_command", return_value=(0, "")), \
                 mock.patch.object(colab_runtime, "probe_comfyui", return_value={"online": False, "nodes": []}):
                stopped = rt.stop(
                    environ={"VIDEO_PROVIDER": "comfyui", "COMFYUI_URL": "http://127.0.0.1:8188"},
                    slot="primary",
                    force=True,
                )
            st_payload = stopped["status"]
            self.assertTrue(st_payload["logs_truncated"])
            top_bytes = len(json.dumps(st_payload["logs"], ensure_ascii=False).encode("utf-8"))
            self.assertLessEqual(top_bytes, colab_runtime.STATUS_LOG_SLOT_MAX_BYTES + 4096)
            p_entry = next(m for m in st_payload["managed_nodes"] if m["slot"] == "primary")
            self.assertTrue(p_entry["logs_truncated"])
            self.assertEqual(p_entry["logs"], st_payload["logs"])

            # ensure_video_runtime: invalid COMFYUI_PRESET (vcfg_invalid=True) + valid COMFYUI_URL + drain_only + needs_pool_url=True.
            out = root / "drain-pool-job"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(
                json.dumps({"provider": "comfyui", "task": "legacy-comfy-task"}), encoding="utf-8",
            )
            env_bad_preset = {
                "VIDEO_PROVIDER": "comfyui",
                "COMFYUI_URL": "http://127.0.0.1:8188",
                "COMFYUI_PRESET": "nonexistent_preset_xyz",
            }
            app = srv_mod.create_app(storage=root / ".workbench", env_path=root / ".env")
            self.addCleanup(app.extensions["jobs"].close)
            probed_urls = []

            def fake_probe(env_arg):
                probed_urls.append(env_arg.get("COMFYUI_URL", ""))
                return {"online": True, "nodes": [{"url": "http://127.0.0.1:8188", "online": True}]}

            with mock.patch.object(colab_runtime, "probe_comfyui", side_effect=fake_probe):
                app.extensions["jobs"].before_video_launch(
                    {"kind": "one", "demo": False, "drain_only": True, "output_dir": str(out), "lang": "en"},
                    env_bad_preset,
                )
            self.assertTrue(any("127.0.0.1:8188" in u for u in probed_urls))

    # Value: protects=workbench/references.py project_prefill emitting path-free reference_groups for cast sharing a picture so cloning a 10-cast shared-image film stays within the 9-image limit; fails_when=project_prefill drops shared grouping and demo clone creates 10 distinct placeholders failing MAX_IMAGES=9; why_new=prior prefill tests only had 1 cast member and never tested shared-picture grouping or >9 cast round-trip; seam=none; no_claim=frontend JS UI wiring beyond /api/jobs payload contract
    def test_prefill_preserves_shared_reference_groups_for_10_cast_clone(self):
        from workbench import references as ref_mod
        from workbench import server as srv_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared_pic = str(root / "shared-group-sheet.png")
            cast = [{"name": f"Role{i}", "look": f"look {i}", "picture": shared_pic} for i in range(10)]
            shot_action = " ".join(f"Role{i}" for i in range(10)) + " stand together"
            saved_req = {
                "kind": "film", "demo": True, "demo_placeholders": True, "frames": "shot",
                "optimize_storyboard": True,
                "film": {
                    "title": "Ten Cast Shared Sheet", "aspect": "9:16", "look": "cinematic",
                    "setting": "hall", "speech": "", "board": None,
                    "cast": cast,
                    "shots": [{"start": 0, "end": 5, "camera": "wide", "action": shot_action, "line": ""}],
                },
            }
            pf = ref_mod.project_prefill(saved_req, lang="en")
            self.assertEqual(pf["reference_groups"], [[f"cast:{i}" for i in range(10)]])
            self.assertNotIn("shared-group-sheet.png", json.dumps(pf))

            app = srv_mod.create_app(storage=root / ".workbench", env_path=root / ".env")
            runner = app.extensions["jobs"]
            self.addCleanup(runner.close)
            client = app.test_client()
            headers = {"X-Workbench": "1", "Host": "127.0.0.1:7860", "Accept-Language": "en"}
            clone_out = root / "cloned-10-cast"
            create_payload = {
                "kind": pf["kind"],
                "demo": True,
                "demo_placeholders": True,
                "frames": pf["frames"],
                "optimize_storyboard": pf["optimize_storyboard"],
                "output_dir": str(clone_out),
                "film": pf["film"],
                "reference_bindings": {},
                "reference_groups": pf["reference_groups"],
            }
            with mock.patch.object(runner, "launch"):
                resp = client.post("/api/jobs", json=create_payload, headers=headers)
            self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
            # All 10 cast entries share 1 placeholder path (passes 9-image limit).
            created_req = json.loads((clone_out / "inputs" / "request.json").read_text(encoding="utf-8"))
            distinct_pics = {c["picture"] for c in created_req["film"]["cast"]}
            self.assertEqual(len(distinct_pics), 1)

    # Value: protects=all untested unsettled_tasks delete matrix cells (frame delete_unforced; frame/segment/frame_edit/segment_edit delete_force_ack) plus script review stale_version and non-boolean approved guard in continue_film; fails_when=delete_unforced allows deleting unsettled frame task, delete_force_ack removes output_dir files or leaves job record behind, or continue_film accepts stale script version / non-True approved flag; why_new=Pass 3 state-machines specialist identified these 6 exact untested matrix cells and the review_request negative-path branch; seam=none; no_claim=live external generation APIs
    def test_unsettled_delete_and_script_review_state_matrix_cells(self):
        from workbench import jobs as jobs_mod
        from workbench import server as srv_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = srv_mod.create_app(storage=root / ".workbench", env_path=root / ".env")
            runner = app.extensions["jobs"]
            self.addCleanup(runner.close)
            client = app.test_client()
            headers = {"X-Workbench": "1", "Host": "127.0.0.1:7860", "Accept-Language": "en"}

            def seed_settled(jid, out_dir, *, operation="pipeline"):
                (out_dir / "inputs").mkdir(parents=True, exist_ok=True)
                rec = {
                    "id": jid, "kind": "film", "demo": False, "output_dir": str(out_dir),
                    "created_at": "2026-12-01T00:00:00+0000", "status": "stopped", "error": None,
                    "lang": "en", "operation": operation, "operation_id": f"op-{jid}",
                }
                runner.records[jid] = rec
                runner.save(rec)
                (runner.storage / "jobs" / f"{jid}.log").write_text("log\n", encoding="utf-8")
                return rec

            # 1. frame x delete_unforced + frame x delete_force_ack
            out_fr = root / "mat-frame"
            seed_settled("matfr1", out_fr, operation="frames")
            (out_fr / "state.json").write_text(json.dumps({"frames": {"s1-1": {"task": "am-1", "file": None}}, "segs": {}}), encoding="utf-8")
            with self.assertRaises(jobs_mod.DeleteBlockedError) as fr_blk:
                runner.delete("matfr1")
            self.assertEqual(fr_blk.exception.blocking_items[0]["kind"], "frame")
            self.assertIn("matfr1", runner.records)
            self.assertTrue((runner.storage / "jobs" / "matfr1.json").is_file())
            self.assertTrue((runner.storage / "jobs" / "matfr1.log").is_file())
            self.assertEqual(runner.delete("matfr1", force=True, acknowledge_unsettled=True), {"deleted": True, "id": "matfr1"})
            self.assertNotIn("matfr1", runner.records)
            self.assertFalse((runner.storage / "jobs" / "matfr1.json").exists())
            self.assertFalse((runner.storage / "jobs" / "matfr1.log").exists())
            self.assertTrue((out_fr / "state.json").is_file())

            # 2. segment x delete_force_ack
            out_seg = root / "mat-seg"
            seed_settled("matseg1", out_seg, operation="pipeline")
            (out_seg / "state.json").write_text(json.dumps({"frames": {}, "segs": {"0": {"task": "rh-seg-1", "file": None}}}), encoding="utf-8")
            self.assertEqual(runner.delete("matseg1", force=True, acknowledge_unsettled=True), {"deleted": True, "id": "matseg1"})
            self.assertNotIn("matseg1", runner.records)
            self.assertFalse((runner.storage / "jobs" / "matseg1.json").exists())
            self.assertTrue((out_seg / "state.json").is_file())

            # 3. frame_edit x delete_force_ack
            out_fe = root / "mat-fe"
            seed_settled("matfe1", out_fe, operation="frame")
            (out_fe / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_fe / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False, "task": "am-edit-1"}), encoding="utf-8")
            self.assertEqual(runner.delete("matfe1", force=True, acknowledge_unsettled=True), {"deleted": True, "id": "matfe1"})
            self.assertNotIn("matfe1", runner.records)
            self.assertFalse((runner.storage / "jobs" / "matfe1.json").exists())
            self.assertTrue((out_fe / "inputs" / "frame-edit.json").is_file())

            # 4. segment_edit x delete_force_ack
            out_se = root / "mat-se"
            seed_settled("matse1", out_se, operation="segment")
            (out_se / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_se / "inputs" / "segment-edit.json").write_text(json.dumps({"number": 1, "revision": "rev1", "applied": False}), encoding="utf-8")
            staged_dir = out_se / "inputs" / "segment-rev1"
            staged_dir.mkdir(parents=True)
            (staged_dir / "state.json").write_text(json.dumps({"segs": {"0": {"task": "rh-staged-1"}}}), encoding="utf-8")
            self.assertEqual(runner.delete("matse1", force=True, acknowledge_unsettled=True), {"deleted": True, "id": "matse1"})
            self.assertNotIn("matse1", runner.records)
            self.assertFalse((runner.storage / "jobs" / "matse1.json").exists())
            self.assertTrue((out_se / "inputs" / "segment-edit.json").is_file())
            self.assertTrue((staged_dir / "state.json").is_file())

            # 5. script x stale_version + continue_film non-True approved guard (review_request)
            out_sc = root / "mat-script-review"
            (out_sc / "inputs").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            (out_sc / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_sc / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            req_sc = {
                "kind": "film", "demo": True, "operation": "frames", "frames": "none",
                "output_dir": str(out_sc), "film": script, "lang": "en",
            }
            (out_sc / "inputs" / "request.json").write_text(json.dumps(req_sc), encoding="utf-8")
            (out_sc / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec_sc = {
                "id": "matsc1", "kind": "film", "demo": True, "output_dir": str(out_sc),
                "created_at": "2026-12-01T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-sc1",
            }
            runner.records["matsc1"] = rec_sc
            runner.save(rec_sc)
            snap_sc = runner.snapshot("matsc1", include_logs=False)
            self.assertEqual(snap_sc["review"]["kind"], "script")
            self.assertFalse(snap_sc["review"]["complete"])

            with mock.patch.object(runner, "launch") as m_launch:
                with self.assertRaises(jobs_mod.InputError) as stale_exc:
                    runner.continue_film("matsc1", {}, {"approved": True, "review_version": "stale-version"})
                self.assertEqual(stale_exc.exception.key, "review_changed")
                r_stale = client.post(
                    "/api/jobs/matsc1/continue",
                    json={"approved": True, "review_version": "stale-version"},
                    headers=headers,
                )
            self.assertEqual(r_stale.status_code, 400)
            self.assertTrue(r_stale.get_json().get("error"))
            m_launch.assert_not_called()
            self.assertFalse(runner.snapshot("matsc1", include_logs=False)["review"]["complete"])

            valid_ver = snap_sc["review"]["version"]
            for bad_approved in (False, "true", 1):
                with mock.patch.object(runner, "launch") as m_launch:
                    with self.assertRaises(jobs_mod.InputError) as bad_exc:
                        runner.continue_film("matsc1", {}, {"approved": bad_approved, "review_version": valid_ver})
                    self.assertEqual(bad_exc.exception.key, "review_request")
                    r_bad = client.post(
                        "/api/jobs/matsc1/continue",
                        json={"approved": bad_approved, "review_version": valid_ver},
                        headers=headers,
                    )
                self.assertEqual(r_bad.status_code, 400)
                self.assertTrue(r_bad.get_json().get("error"))
                m_launch.assert_not_called()


class ShipStep7AuditCoverageGapsTest(unittest.TestCase):
    """Targeted coverage for h3ref/control.py safe_read_text_bounded and UTF-8 BOM safe_read_json paths."""

    # Value: protects=control.safe_read_text_bounded 2 MiB cap, invalid UTF-8 fallback, symlink/FIFO fail-closed, and Jobs.snapshot bounded redacted report.md; fails_when=Jobs.snapshot reverts to unbounded read_text, leaks symlinked report.md, blocks on FIFO report.md, or exposes secrets in bounded report; why_new=no existing test calls safe_read_text_bounded or verifies oversized, invalid-UTF-8, symlinked, or FIFO report.md in Jobs.snapshot; seam=none; no_claim=Windows NTFS junction/named-pipe kernel semantics (POSIX symlink/FIFO subtests skipped on Windows, unit test only)
    def test_safe_read_text_bounded_caps_report_and_blocks_symlink_fifo_in_snapshot(self):
        from h3ref import control
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Direct bounded read: caps bytes, tolerates invalid UTF-8, returns "" for missing/dir.
            big_txt = root / "bounded.txt"
            big_txt.write_text("HEAD_MARKER-" + ("A" * 2048) + "-TAIL_BEYOND_CAP", encoding="utf-8")
            got = control.safe_read_text_bounded(big_txt, max_bytes=1024)
            self.assertEqual(len(got.encode("utf-8")), 1024)
            self.assertTrue(got.startswith("HEAD_MARKER-"))
            self.assertNotIn("TAIL_BEYOND_CAP", got)

            bad_utf8 = root / "bad-utf8.txt"
            bad_utf8.write_bytes(b"prefix-\xff\xfe-suffix")
            decoded = control.safe_read_text_bounded(bad_utf8, max_bytes=1024)
            self.assertIn("prefix-", decoded)
            self.assertIn("\ufffd", decoded)
            self.assertIn("-suffix", decoded)

            self.assertEqual(control.safe_read_text_bounded(root / "missing.txt"), "")
            subdir = root / "adir"
            subdir.mkdir()
            self.assertEqual(control.safe_read_text_bounded(subdir), "")

            # 2. POSIX symlink and FIFO fail closed immediately without blocking or leaking.
            if os.name != "nt":
                secret_target = root / "external-secret.txt"
                secret_target.write_text("TOP_SECRET_EXTERNAL", encoding="utf-8")
                sym = root / "sym-report.md"
                sym.symlink_to(secret_target)
                self.assertEqual(control.safe_read_text_bounded(sym), "")

                fifo = root / "fifo-report.md"
                os.mkfifo(fifo)
                self.assertEqual(control.safe_read_text_bounded(fifo), "")

            # 3. End-to-end Jobs.snapshot() bounds >2 MiB report.md and redacts secrets.
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)
            secret_tok = "sk-report-secret-1234567890"
            runner.remember_secrets({"APIMART_API_KEY": secret_tok})
            out = root / "big-report-job"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": True, "output_dir": str(out), "lang": "en"}),
                encoding="utf-8",
            )
            (out / "state.json").write_text(json.dumps({}), encoding="utf-8")
            report_path = out / "report.md"
            payload_2m = f"Report token={secret_tok}\n" + ("R" * (2 * 1024 * 1024)) + "\nBEYOND_2MIB_MARKER\n"
            report_path.write_text(payload_2m, encoding="utf-8")
            rec = {
                "id": "bigrep1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-br1",
            }
            runner.records["bigrep1"] = rec
            runner.save(rec)

            snap = runner.snapshot("bigrep1", include_logs=False)
            self.assertLessEqual(len(snap["report"].encode("utf-8")), 2 * 1024 * 1024)
            self.assertIn("[REDACTED]", snap["report"])
            self.assertNotIn(secret_tok, snap["report"])
            self.assertNotIn("BEYOND_2MIB_MARKER", snap["report"])

            if os.name != "nt":
                ext_rep = root / "outside-report.md"
                ext_rep.write_text("OUTSIDE_REPORT_SECRET", encoding="utf-8")
                report_path.unlink()
                report_path.symlink_to(ext_rep)
                snap_sym = runner.snapshot("bigrep1", include_logs=False)
                self.assertEqual(snap_sym["report"], "")
                self.assertNotIn("OUTSIDE_REPORT_SECRET", snap_sym["report"])

    # Value: protects=control.safe_read_json and storyboard.load_film_safe UTF-8 BOM decoding across state.json, request.json, and inputs/film.json; fails_when=utf-8-sig decoding reverts to utf-8 so BOM-prefixed JSON returns unreadable=True and locks jobs out via state_unreadable=True; why_new=only JS create.js tests UTF-8 BOM parsing, zero Python tests write BOM-prefixed JSON files to control.safe_read_json or Jobs.snapshot; seam=none; no_claim=UTF-16/UTF-32 BOM encodings or Windows Notepad runtime I/O (unit test writing real UTF-8 BOM bytes to temp files)
    def test_safe_read_json_and_storyboard_load_accept_utf8_bom_files(self):
        from PIL import Image
        from h3ref import control
        from workbench import server as srv_mod
        from workbench import storyboard as sb_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Direct control.safe_read_json with UTF-8 BOM dict, non-dict, and max_bytes boundary.
            bom_dict = root / "bom-dict.json"
            bom_dict.write_bytes(b"\xef\xbb\xbf" + json.dumps({"ok": True, "title": "测试"}, ensure_ascii=False).encode("utf-8"))
            parsed, bad = control.safe_read_json(bom_dict)
            self.assertFalse(bad)
            self.assertEqual(parsed, {"ok": True, "title": "测试"})

            bom_list = root / "bom-list.json"
            bom_list.write_bytes(b"\xef\xbb\xbf[1, 2, 3]")
            self.assertEqual(control.safe_read_json(bom_list, require_dict=True), (None, True))
            self.assertEqual(control.safe_read_json(bom_list, require_dict=False), ([1, 2, 3], False))

            self.assertEqual(control.safe_read_json(bom_dict, max_bytes=8), (None, True))

            # 2. End-to-end film job with UTF-8 BOM film.json, request.json, and state.json.
            app = srv_mod.create_app(storage=root / ".workbench", env_path=root / ".env")
            runner = app.extensions["jobs"]
            self.addCleanup(runner.close)
            client = app.test_client()
            host = {"Host": "127.0.0.1:7860"}

            out = root / "bom-film-job"
            (out / "inputs").mkdir(parents=True)
            cast_img = root / "bom-cast.png"
            Image.new("RGB", (32, 32), "#336699").save(cast_img)
            script = _sample_film(root, shots=1)
            script["title"] = "BOM Film"
            script["cast"] = [{"name": "Hero", "look": "blue coat", "picture": str(cast_img)}]
            script["shots"][0]["action"] = "Hero walks forward"
            req = {
                "kind": "film", "demo": False, "operation": "frames", "frames": "shot",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "film.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(script, ensure_ascii=False).encode("utf-8"))
            (out / "inputs" / "request.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(req, ensure_ascii=False).encode("utf-8"))
            (out / "state.json").write_bytes(b"\xef\xbb\xbf" + json.dumps({"frames": {}, "segs": {}}).encode("utf-8"))

            loaded = sb_mod.load_film_safe(out, "film.json", check_images=False, normalized_times=True)
            self.assertEqual(loaded["title"], "BOM Film")

            rec = {
                "id": "bomfilm1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-bom1",
            }
            runner.records["bomfilm1"] = rec
            runner.save(rec)

            snap = runner.snapshot("bomfilm1", include_logs=False)
            self.assertFalse(snap["state_unreadable"])
            self.assertEqual(len(snap["storyboard"]), 1)
            self.assertEqual(snap["review"]["total"], 1)

            r_char = client.get("/api/jobs/bomfilm1/characters/0", headers=host)
            try:
                self.assertEqual(r_char.status_code, 200)
            finally:
                r_char.close()
            r_ref = client.get("/api/jobs/bomfilm1/frames/s1-1/references/0", headers=host)
            try:
                self.assertEqual(r_ref.status_code, 200)
            finally:
                r_ref.close()
            r_prefill = client.get("/api/jobs/bomfilm1/prefill", headers=host)
            self.assertEqual(r_prefill.status_code, 200)
            self.assertEqual(r_prefill.get_json()["film"]["title"], "BOM Film")


class ShipPass1ReviewFixesRegressionsTest(unittest.TestCase):
    """Regressions for Pass 1 pre-landing review fixes (seeded state.json, queued recovery, one-sided delete guard)."""

    # Value: protects=Jobs.create() seeding initial state.json for non-demo jobs and Jobs.__init__ queued-without-pid recovery without bricking live pre-write jobs; fails_when=startup recovery sets state_unreadable=True on live jobs created via Jobs.create() or pre-fix queued records with pid=None, permanently blocking resume and unforced delete; why_new=prior startup-recovery tests only tested manually constructed running records without state.json, never real Jobs.create() pre-write crash recovery or queued-without-pid upgrade recovery; seam=none; no_claim=live OS worker crash timing (unit test simulating persisted pre-write state)
    def test_create_seeds_state_json_and_queued_without_pid_recovers_cleanly(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)

            out_one = root / "live-one"
            out_film = root / "live-film"
            ref_img = root / "ref.png"
            from PIL import Image
            Image.new("RGB", (16, 16), "#335577").save(ref_img)
            script = _sample_film(root, shots=1)

            with mock.patch("workbench.jobs.preflight"), mock.patch.object(runner, "launch"):
                snap_one = runner.create(
                    {
                        "kind": "one",
                        "demo": False,
                        "prompt": "A person walks in the rain.",
                        "output_dir": str(out_one),
                        "seconds": 5,
                        "aspect": "9:16",
                        "images": [str(ref_img)],
                    },
                    {"RUNNINGHUB_API_KEY": "fake-rh"},
                    "en",
                )
                runner.records[snap_one["id"]]["status"] = "succeeded"
                snap_film = runner.create(
                    {
                        "kind": "film",
                        "demo": False,
                        "frames": "none",
                        "output_dir": str(out_film),
                        "film": script,
                    },
                    {"RUNNINGHUB_API_KEY": "fake-rh"},
                    "en",
                )

            self.assertEqual(json.loads((out_one / "state.json").read_text(encoding="utf-8")), {})
            self.assertEqual(
                json.loads((out_film / "state.json").read_text(encoding="utf-8")),
                {"frames": {}, "segs": {}},
            )

            # Simulate crash during pre-rewrite window on the live 'one' job (worker never wrote state.json yet).
            one_id = snap_one["id"]
            rec_one = runner.records[one_id]
            rec_one["status"] = "running"
            rec_one["pid"] = 999999
            runner.save(rec_one)

            # Simulate pre-fix queued record with pid=None and no state.json on disk.
            out_q = root / "legacy-queued"
            (out_q / "inputs").mkdir(parents=True)
            (out_q / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": False, "prompt": "hi", "output_dir": str(out_q), "lang": "en"}),
                encoding="utf-8",
            )
            (storage / "jobs" / "legq1.json").write_text(
                json.dumps({
                    "id": "legq1", "kind": "one", "demo": False, "status": "queued",
                    "output_dir": str(out_q), "operation": "pipeline", "operation_id": "op-lq1",
                    "lang": "en",
                }),
                encoding="utf-8",
            )

            # Re-instantiate Jobs to trigger startup crash recovery.
            with mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False):
                restarted = jobs_mod.Jobs(root, storage)
            self.addCleanup(restarted.close)

            one_after = restarted.snapshot(one_id, include_logs=False)
            self.assertEqual(one_after["status"], "interrupted")
            self.assertFalse(one_after["state_unreadable"])
            self.assertTrue(one_after["can_resume_video"])
            restarted.delete(one_id)
            self.assertNotIn(one_id, restarted.records)

            q_after = restarted.snapshot("legq1", include_logs=False)
            self.assertEqual(q_after["status"], "interrupted")
            self.assertFalse(q_after["state_unreadable"])

            # Externally deleting state.json on a running paid film job still fails closed on startup recovery.
            film_id = snap_film["id"]
            (out_film / "state.json").unlink()
            rec_film = restarted.records[film_id]
            rec_film["status"] = "running"
            rec_film["pid"] = 999998
            restarted.save(rec_film)
            with mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False):
                restarted2 = jobs_mod.Jobs(root, storage)
            self.addCleanup(restarted2.close)
            self.assertTrue(restarted2.records[film_id]["state_unreadable"])
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                restarted2.delete(film_id)

    # Value: protects=two-factor unsettled DELETE guard requiring BOTH force=True AND acknowledge_unsettled=True across Jobs.delete() and HTTP DELETE /api/jobs/<id>; fails_when=either force=True alone or acknowledge_unsettled=True alone deletes an unsettled job record; why_new=prior tests checked force=False+ack=False and non-bool string 'true' rejected by server.py before Jobs.delete(), leaving one-sided confirmation combinations untested; seam=none; no_claim=UI modal interaction (unit + Flask test client only)
    def test_delete_unsettled_requires_both_force_and_literal_true_ack(self):
        from workbench import jobs as jobs_mod
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("", encoding="utf-8")
            storage = root / "storage"
            app = create_app(storage=storage, env_path=root / ".env")
            runner = app.extensions["jobs"]
            self.addCleanup(runner.close)
            client = app.test_client()
            headers = {"Host": "127.0.0.1", "X-Workbench": "1"}

            out = root / "unsettled-one-sided"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "film", "demo": False, "output_dir": str(out), "lang": "en"}),
                encoding="utf-8",
            )
            (out / "state.json").write_text(
                json.dumps({"frames": {"s1-1": {"task": "t-live-9", "task_pending": True}}, "segs": {}}),
                encoding="utf-8",
            )
            rec = {
                "id": "onesided1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "stopped", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-os1",
            }
            runner.records["onesided1"] = rec
            runner.save(rec)
            log_path = storage / "jobs" / "onesided1.log"
            log_path.write_text("job log line\n", encoding="utf-8")

            with self.assertRaises(jobs_mod.DeleteBlockedError):
                runner.delete("onesided1", force=False, acknowledge_unsettled=True)
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                runner.delete("onesided1", force=True, acknowledge_unsettled=False)

            for path, payload in (
                ("/api/jobs/onesided1", {"acknowledge_unsettled": True}),
                ("/api/jobs/onesided1?force=1", {"acknowledge_unsettled": False}),
                ("/api/jobs/onesided1?force=1", None),
            ):
                resp = client.delete(path, json=payload, headers=headers) if payload is not None else client.delete(path, headers=headers)
                self.assertEqual(resp.status_code, 400, (path, payload, resp.get_json()))
                self.assertEqual(resp.get_json().get("code"), "job_delete_unsettled_tasks")

            self.assertIn("onesided1", runner.records)
            self.assertTrue((storage / "jobs" / "onesided1.json").exists())
            self.assertTrue(log_path.exists())


class ShipPass2StateSeededAndMissingStateRegressionsTest(unittest.TestCase):
    """Regressions for Pass 2 security & red-team missing-state fail-closed fixes."""

    # Value: protects=state_seeded marker on Jobs.create()/Jobs.restart() so crashing in queued+pid=None with missing state.json fails closed without exposing state_seeded in public snapshots/summaries; fails_when=require_state_file relaxes queued+pid=None records created/restarted with seeded state.json and permits unforced delete or paid re-submission; why_new=prior startup test only checked legacy queued records without state_seeded, never create()/restart() queued crash windows; seam=none; no_claim=live OS SIGKILL timing (unit test simulating crash before Popen pid persist)
    def test_resumed_and_created_live_jobs_crashing_while_queued_with_missing_state_fail_closed(self):
        from PIL import Image
        from workbench import jobs as jobs_mod
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)
            ref_img = root / "ref.png"
            Image.new("RGB", (16, 16), "#335577").save(ref_img)

            # 1. Newly created live job has state_seeded=True internally (omitted from snapshot/summaries).
            out_created = root / "created-queued"
            with mock.patch("workbench.jobs.preflight"), mock.patch.object(runner, "launch"):
                snap_c = runner.create(
                    {
                        "kind": "one", "demo": False, "prompt": "walk", "output_dir": str(out_created),
                        "seconds": 5, "aspect": "9:16", "images": [str(ref_img)],
                    },
                    {"RUNNINGHUB_API_KEY": "fake-rh"},
                    "en",
                )
            cid = snap_c["id"]
            self.assertTrue(runner.records[cid].get("state_seeded"))
            self.assertNotIn("state_seeded", snap_c)
            self.assertNotIn("state_seeded", runner.summaries()[0])

            # Crash while status='queued', pid=None after state.json disappears -> fails closed.
            (out_created / "state.json").unlink()
            with mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False):
                restarted = jobs_mod.Jobs(root, storage)
            self.addCleanup(restarted.close)
            self.assertTrue(restarted.records[cid]["state_unreadable"])
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                restarted.delete(cid)

            # 2. Resumed live job (legacy record without state_seeded) sets state_seeded=True on restart().
            out_res = root / "resumed-queued"
            (out_res / "inputs").mkdir(parents=True)
            (out_res / "inputs" / "prompt.txt").write_text("walk", encoding="utf-8")
            (out_res / "inputs" / "request.json").write_text(
                json.dumps({
                    "kind": "one", "demo": False, "prompt": "walk", "output_dir": str(out_res),
                    "seconds": 5, "aspect": "9:16", "images": [str(ref_img)], "lang": "en",
                }),
                encoding="utf-8",
            )
            (out_res / "state.json").write_text(json.dumps({"task": "t-paid-1", "provider": "runninghub"}), encoding="utf-8")
            rec_r = {
                "id": "resq1", "kind": "one", "demo": False, "output_dir": str(out_res),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-rq1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            restarted.records["resq1"] = rec_r
            restarted.save(rec_r)
            with mock.patch("workbench.jobs.preflight"), mock.patch.object(restarted, "launch"):
                restarted.resume("resq1", {"RUNNINGHUB_API_KEY": "fake-rh"})
            self.assertEqual(restarted.records["resq1"]["status"], "queued")
            self.assertIsNone(restarted.records["resq1"].get("pid"))
            self.assertTrue(restarted.records["resq1"].get("state_seeded"))

            # Crash during queued/pid=None window after state.json disappears -> fails closed.
            (out_res / "state.json").unlink()
            with mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False):
                restarted2 = jobs_mod.Jobs(root, storage)
            self.addCleanup(restarted2.close)
            self.assertTrue(restarted2.records["resq1"]["state_unreadable"])
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                restarted2.delete("resq1")
            with self.assertRaises(InputError):
                restarted2.resume("resq1", {"RUNNINGHUB_API_KEY": "fake-rh"})

    # Value: protects=runtime settlement paths (_finalize_run_locked, unverified orphan-stop in _snapshot, live film pipeline zero-exit) failing closed when state.json vanishes mid-run; fails_when=runtime settlement calls _persist_settled_summary_fields(require_state_file=False) or film zero-exit accepts st_doc is None and marks state_unreadable=False; why_new=prior tests only tested Jobs.__init__ startup crash recovery, never live worker exit or unverified orphan-stop settlement with vanished state.json; seam=none; no_claim=live OS process signals (unit test driving _finalize_run_locked, _snapshot, and _sync_completed_outputs_on_zero_exit)
    def test_runtime_settlement_and_unverified_orphan_stop_fail_closed_when_state_missing(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)

            # 1. _finalize_run_locked with live child + missing state.json fails closed.
            out_fin = root / "fin-missing"
            (out_fin / "inputs").mkdir(parents=True)
            req_fin = {"kind": "one", "demo": False, "output_dir": str(out_fin), "lang": "en", "operation": "pipeline"}
            (out_fin / "inputs" / "request.json").write_text(json.dumps(req_fin), encoding="utf-8")
            rec_fin = {
                "id": "finmiss1", "kind": "one", "demo": False, "output_dir": str(out_fin),
                "created_at": "2026-12-02T00:00:00+0000", "status": "failed", "error": "boom",
                "lang": "en", "operation": "pipeline", "operation_id": "op-fm1", "state_seeded": True,
            }
            runner.records["finmiss1"] = rec_fin
            runner.save(rec_fin)
            rs = jobs_mod.RunState("op-fm1")
            fake_child = mock.MagicMock()
            with runner.lock:
                runner._finalize_run_locked("finmiss1", rec_fin, req_fin, rs, fake_child, False)
            self.assertTrue(runner.records["finmiss1"]["state_unreadable"])
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                runner.delete("finmiss1")

            # 2. Unverified orphan-stop settlement in _snapshot with missing state.json fails closed.
            out_orph = root / "orph-missing"
            (out_orph / "inputs").mkdir(parents=True)
            (out_orph / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": False, "output_dir": str(out_orph), "lang": "en"}),
                encoding="utf-8",
            )
            rec_orph = {
                "id": "orphmiss1", "kind": "one", "demo": False, "output_dir": str(out_orph),
                "created_at": "2026-12-02T00:00:00+0000", "status": "interrupted", "stop_requested": True,
                "error": None, "lang": "en", "operation": "pipeline", "operation_id": "op-om1",
            }
            runner.records["orphmiss1"] = rec_orph
            runner.save(rec_orph)
            with mock.patch.object(runner, "_record_owns_live_process", return_value=(False, None)):
                snap_orph = runner.snapshot("orphmiss1", include_logs=False)
            self.assertEqual(snap_orph["status"], "stopped")
            self.assertTrue(snap_orph["state_unreadable"])
            self.assertTrue(runner.records["orphmiss1"]["state_unreadable"])
            with self.assertRaises(jobs_mod.DeleteBlockedError):
                runner.delete("orphmiss1")

            # 3. Live film pipeline zero-exit rejects missing state.json instead of marking succeeded.
            out_film = root / "film-zero-missing"
            (out_film / "inputs").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            req_film = {
                "kind": "film", "demo": False, "output_dir": str(out_film), "lang": "en",
                "operation": "pipeline", "frames": "none", "film": script,
            }
            (out_film / "inputs" / "request.json").write_text(json.dumps(req_film), encoding="utf-8")
            (out_film / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            rec_film = {
                "id": "filmzm1", "kind": "film", "demo": False, "output_dir": str(out_film),
                "status": "running", "error": None, "lang": "en", "operation": "pipeline", "operation_id": "op-fzm1",
            }
            with self.assertRaises(OSError) as zero_err:
                runner._sync_completed_outputs_on_zero_exit(req_film, rec_film, "en")
            self.assertIn("state.json", str(zero_err.exception))

    # Value: protects=_missing_expected_state_file checking frame-edit.json, segment-edit.json, and segment-<rev>/state.json during crash recovery even when has_unsettled_tasks was popped/overwritten, plus segments.prepare_regeneration seeding staged state.json; fails_when=require_state_file=True crash recovery ignores missing operation files because record['has_unsettled_tasks'] is False; why_new=prior tests always kept has_unsettled_tasks=True in memory instead of running Jobs.__init__ crash recovery which pops has_unsettled_tasks first; seam=none; no_claim=live worker crash timing (unit test driving Jobs.__init__ and segments.prepare_regeneration)
    def test_crashed_running_frame_and_segment_ops_fail_closed_when_pending_state_missing(self):
        from workbench import jobs as jobs_mod
        from workbench import segments as seg_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)

            # (a) Crashed running operation='frame' with intact settled root state.json and missing inputs/frame-edit.json.
            out_f = root / "op-frame-miss"
            (out_f / "inputs").mkdir(parents=True)
            (out_f / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (storage / "jobs" / "opfm1.json").write_text(
                json.dumps({
                    "id": "opfm1", "kind": "film", "demo": False, "output_dir": str(out_f),
                    "status": "running", "pid": 999997, "operation": "frame", "operation_id": "op-f1",
                }),
                encoding="utf-8",
            )

            # (b) Crashed running operation='segment' with unapplied segment-edit.json and missing staged state.json.
            out_s = root / "op-seg-miss"
            (out_s / "inputs").mkdir(parents=True)
            (out_s / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_s / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "revdead123", "applied": False}),
                encoding="utf-8",
            )
            (storage / "jobs" / "opsm1.json").write_text(
                json.dumps({
                    "id": "opsm1", "kind": "film", "demo": False, "output_dir": str(out_s),
                    "status": "running", "pid": 999996, "operation": "segment", "operation_id": "op-s1",
                }),
                encoding="utf-8",
            )

            with mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False):
                runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)

            for jid in ("opfm1", "opsm1"):
                self.assertTrue(runner.records[jid]["state_unreadable"], jid)
                with self.assertRaises(jobs_mod.DeleteBlockedError):
                    runner.delete(jid)

            # (c) segments.prepare_regeneration() seeds inputs/segment-<rev>/state.json synchronously.
            out_prep = root / "prep-seeded"
            (out_prep / "inputs").mkdir(parents=True)
            (out_prep / "clips").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            (out_prep / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_prep / "clips" / "seg1.mp4").write_bytes(b"MP4")
            (out_prep / "state.json").write_text(
                json.dumps({"frames": {}, "segs": {"0": {"zh": "walk", "file": str(out_prep / "clips" / "seg1.mp4"), "cny": 0.1}}}),
                encoding="utf-8",
            )
            req_prep = {"kind": "film", "demo": False, "frames": "none", "output_dir": str(out_prep), "film": script, "lang": "en"}
            (out_prep / "inputs" / "request.json").write_text(json.dumps(req_prep), encoding="utf-8")
            view0 = seg_mod.view(
                req_prep,
                [{"name": "clips/seg1.mp4", "path": "clips/seg1.mp4", "url": "/clips/seg1.mp4", "kind": "video"}],
                editable=True,
            )
            rev = seg_mod.prepare_regeneration(
                req_prep,
                1,
                view0[0]["version"],
                prompt="walk forward",
                prompt_format="source",
                prompt_version=view0[0]["prompt_version"],
            )
            staged_st = out_prep / "inputs" / f"segment-{rev}" / "state.json"
            self.assertTrue(staged_st.is_file())
            self.assertEqual(json.loads(staged_st.read_text(encoding="utf-8")), {"frames": {}, "segs": {}})

    # Value: protects=_snapshot() and _compute_disk_summary() legacy_untracked check for interrupted live orphans with missing state.json while output_dir exists; fails_when=interrupted live orphan missing tracking keys shows state_unreadable=False in snapshot()/summaries() and allows resume() to launch duplicate paid work; why_new=prior tests only checked missing output_dir or delete(), never existing output_dir without state.json on interrupted orphan records missing tracking keys; seam=none; no_claim=live OS process liveness (unit test mocking _posix_group_alive)
    def test_interrupted_live_orphan_with_missing_state_blocks_resume_after_exit(self):
        from workbench import jobs as jobs_mod
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)
            out = root / "live-orphan-missing"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "prompt.txt").write_text("walk", encoding="utf-8")
            (out / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": False, "prompt": "walk", "output_dir": str(out), "lang": "en"}),
                encoding="utf-8",
            )
            (storage / "jobs" / "orphlive1.json").write_text(
                json.dumps({
                    "id": "orphlive1", "kind": "one", "demo": False, "output_dir": str(out),
                    "created_at": "2026-12-02T00:00:00+0000",
                    "status": "running", "pid": 999995, "operation": "pipeline", "operation_id": "op-ol1", "lang": "en",
                }),
                encoding="utf-8",
            )

            # Startup while orphan is still alive persists status='interrupted' without tracking flags.
            with mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=True):
                runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)
            self.assertEqual(runner.records["orphlive1"]["status"], "interrupted")
            self.assertNotIn("has_unsettled_tasks", runner.records["orphlive1"])

            # After orphan exits with state.json still missing, snapshot(), summaries(), delete(), and resume() all fail closed.
            with mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False):
                snap = runner.snapshot("orphlive1", include_logs=False)
                sums = runner.summaries()
                self.assertTrue(snap["state_unreadable"])
                self.assertTrue(sums[0]["state_unreadable"])
                with self.assertRaises(jobs_mod.DeleteBlockedError):
                    runner.delete("orphlive1")
                with self.assertRaises(InputError):
                    runner.resume("orphlive1", {"RUNNINGHUB_API_KEY": "fake-rh"})


class OrphanDowngradeRedactionDeadlockRegressionsTest(unittest.TestCase):
    """Regression suite for Pass 3 read-only review and Step 11 cross-model/adversarial fixes."""

    def _seed_two_shot_film(self, out: Path, *, frames_mode: str = "shot"):
        (out / "inputs").mkdir(parents=True, exist_ok=True)
        (out / "frames").mkdir(parents=True, exist_ok=True)
        (out / "clips").mkdir(parents=True, exist_ok=True)
        film_doc = _sample_film(out, shots=2)
        film_doc["shots"][0]["start"], film_doc["shots"][0]["end"] = 0.0, 10.0
        film_doc["shots"][1]["start"], film_doc["shots"][1]["end"] = 10.0, 20.0
        (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
        (out / "frames" / "s1-1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 24)
        (out / "frames" / "s2-1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 24)
        req = {
            "kind": "film",
            "demo": False,
            "output_dir": str(out),
            "lang": "en",
            "frames": frames_mode,
            "operation": "pipeline",
            "film": film_doc,
        }
        (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
        return req

    # Value: protects=live orphan exit and multi-task missing staged state failing closed; fails_when=exited orphan clears missing-state guard or multi-task job deletes/summarizes cleanly without staged state.json; why_new=earlier missing-state tests covered single-task or live-PID orphans only; seam=none; no_claim=external filesystem recovery
    def test_exited_live_orphan_and_multitask_missing_staged_state_fail_closed(self):
        from workbench import jobs as jobs_mod
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "storage"
            (storage / "jobs").mkdir(parents=True)

            # A) Exited live orphan with intact root state.json but missing staged segment-<rev>/state.json
            #    and another exited live orphan operation='frame' with missing inputs/frame-edit.json.
            out_seg = root / "orphan-seg"
            req_seg = self._seed_two_shot_film(out_seg)
            req_seg["operation"] = "segment"
            req_seg["segment"] = 1
            (out_seg / "inputs" / "request.json").write_text(json.dumps(req_seg), encoding="utf-8")
            (out_seg / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_seg / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "rev-miss", "applied": False, "prompt": "p"}),
                encoding="utf-8",
            )
            (storage / "jobs" / "orphseg1.json").write_text(
                json.dumps({
                    "id": "orphseg1", "kind": "film", "demo": False, "output_dir": str(out_seg),
                    "created_at": "2026-12-02T00:00:00+0000",
                    "status": "running", "pid": 999991, "operation": "segment", "operation_id": "op-os1", "lang": "en",
                }),
                encoding="utf-8",
            )

            out_fr = root / "orphan-fr"
            req_fr = self._seed_two_shot_film(out_fr)
            req_fr["operation"] = "frame"
            (out_fr / "inputs" / "request.json").write_text(json.dumps(req_fr), encoding="utf-8")
            (out_fr / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (storage / "jobs" / "orphfr1.json").write_text(
                json.dumps({
                    "id": "orphfr1", "kind": "film", "demo": False, "output_dir": str(out_fr),
                    "created_at": "2026-12-02T00:00:01+0000",
                    "status": "running", "pid": 999992, "operation": "frame", "operation_id": "op-of1", "lang": "en",
                }),
                encoding="utf-8",
            )

            with mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=True):
                runner = jobs_mod.Jobs(root, storage)
            self.addCleanup(runner.close)
            self.assertEqual(runner.records["orphseg1"]["status"], "interrupted")
            self.assertEqual(runner.records["orphfr1"]["status"], "interrupted")

            with mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False):
                self.assertTrue(runner.snapshot("orphseg1", include_logs=False)["state_unreadable"])
                self.assertTrue(runner.snapshot("orphfr1", include_logs=False)["state_unreadable"])
                by_id = {s["id"]: s for s in runner.summaries()}
                self.assertTrue(by_id["orphseg1"]["state_unreadable"])
                self.assertTrue(by_id["orphfr1"]["state_unreadable"])
                with self.assertRaises(jobs_mod.DeleteBlockedError):
                    runner.delete("orphseg1")
                with self.assertRaises(jobs_mod.DeleteBlockedError):
                    runner.delete("orphfr1")
                with self.assertRaises(InputError):
                    runner.resume("orphseg1", {"RUNNINGHUB_API_KEY": "fake-rh"})
                # _record_owns_live_process(mutate_stale=True) persists state_unreadable=True once pid is cleared.
                self.assertTrue(runner.records["orphseg1"].get("state_unreadable"))
                self.assertTrue(runner.records["orphfr1"].get("state_unreadable"))

            # B) Another in-flight segment task must NOT mask missing inputs/segment-<rev>/state.json.
            out_multi = root / "multi-unsettled"
            self._seed_two_shot_film(out_multi)
            (out_multi / "state.json").write_text(
                json.dumps({
                    "frames": {},
                    "segs": {"1": {"task": "rh-seg2-live", "submitted": 1.0, "provider": "runninghub"}},
                }),
                encoding="utf-8",
            )
            (out_multi / "inputs" / "segment-edit.json").write_text(
                json.dumps({"number": 1, "revision": "rev-missing-multi", "applied": False, "prompt": "p"}),
                encoding="utf-8",
            )
            rec_multi = {
                "id": "multimiss1", "kind": "film", "demo": False, "output_dir": str(out_multi),
                "created_at": "2026-12-02T00:00:02+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-mm1",
                "has_unsettled_tasks": True, "state_unreadable": False,
            }
            runner.records["multimiss1"] = rec_multi
            runner.save(rec_multi)
            snap_multi = runner.snapshot("multimiss1", include_logs=False)
            self.assertTrue(snap_multi["has_unsettled_tasks"])
            self.assertTrue(snap_multi["state_unreadable"])
            runner.invalidate_summary_cache("multimiss1")
            sum_multi = {s["id"]: s for s in runner.summaries()}["multimiss1"]
            self.assertTrue(sum_multi["state_unreadable"])

    # Value: protects=prepare_downgrade refusal on state_unreadable/active stopped PGID and restoration of _restore_operation=frame; fails_when=downgrade converts unreadable or live-PGID jobs or leaves drain_only/_restore_operation behind; why_new=prior downgrade tests did not cover stopped PGID or _restore_operation=frame cleanup; seam=none; no_claim=Windows job-object termination
    def test_prepare_downgrade_checks_state_unreadable_ops_stopped_pgid_and_restores_drain_frame(self):
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # A) state_unreadable=True + has_unsettled_tasks=False + intact state.json + missing frame-edit.json blocks.
            st_a = root / "st-a"
            (st_a / "jobs").mkdir(parents=True)
            out_a = root / "out-a"
            self._seed_two_shot_film(out_a)
            (out_a / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (st_a / "jobs" / "dga1.json").write_text(
                json.dumps({
                    "id": "dga1", "kind": "film", "demo": False, "output_dir": str(out_a),
                    "status": "stopped", "operation": "frame",
                    "has_unsettled_tasks": False, "state_unreadable": True,
                }),
                encoding="utf-8",
            )
            cnt_a, _, blk_a = pd.prepare_downgrade(st_a, dry_run=True)
            self.assertEqual(cnt_a, 0)
            self.assertTrue(any("frame-edit.json" in b for b in blk_a), blk_a)

            # B) status='stopped' carrying a live non-reused POSIX PGID without worker.lock blocks.
            if os.name != "nt":
                st_b = root / "st-b"
                (st_b / "jobs").mkdir(parents=True)
                out_b = root / "out-b"
                (out_b / "inputs").mkdir(parents=True)
                (out_b / "state.json").write_text(json.dumps({}), encoding="utf-8")
                (st_b / "jobs" / "dgb1.json").write_text(
                    json.dumps({
                        "id": "dgb1", "kind": "one", "demo": False, "output_dir": str(out_b),
                        "status": "stopped", "pid": 54321, "operation": "pipeline",
                        "has_unsettled_tasks": False, "state_unreadable": False,
                    }),
                    encoding="utf-8",
                )
                with mock.patch.object(pd, "_posix_group_alive", return_value=True), \
                     mock.patch.object(pd, "_pid_reused", return_value=False):
                    cnt_b, _, blk_b = pd.prepare_downgrade(st_b, dry_run=True)
                self.assertEqual(cnt_b, 0)
                self.assertTrue(any("process group" in b for b in blk_b), blk_b)

            # C) _restore_operation='frame' in inputs/request.json is restored during downgrade conversion.
            st_c = root / "st-c"
            (st_c / "jobs").mkdir(parents=True)
            out_c = root / "out-c"
            req_c = self._seed_two_shot_film(out_c)
            req_c.update(operation="pipeline", drain_only=True, drain_no_assemble=True, _restore_operation="frame")
            (out_c / "inputs" / "request.json").write_text(json.dumps(req_c), encoding="utf-8")
            (out_c / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out_c / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (st_c / "jobs" / "dgc1.json").write_text(
                json.dumps({
                    "id": "dgc1", "kind": "film", "demo": False, "output_dir": str(out_c),
                    "status": "stopped", "operation": "pipeline",
                    "has_unsettled_tasks": False, "state_unreadable": False,
                }),
                encoding="utf-8",
            )
            cnt_c, ids_c, blk_c = pd.prepare_downgrade(st_c, dry_run=False)
            self.assertEqual(blk_c, [])
            self.assertEqual((cnt_c, ids_c), (1, ["dgc1"]))
            converted_rec = json.loads((st_c / "jobs" / "dgc1.json").read_text(encoding="utf-8"))
            restored_req = json.loads((out_c / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(converted_rec["status"], "interrupted")
            self.assertEqual(converted_rec["operation"], "frame")
            self.assertEqual(restored_req["operation"], "frame")
            self.assertNotIn("_restore_operation", restored_req)
            self.assertNotIn("drain_only", restored_req)
            self.assertNotIn("drain_no_assemble", restored_req)

    # Value: protects=colab_runtime redacting secrets before MAX_READER_LINE_BYTES and STATUS_LOG_SLOT_MAX_BYTES truncation; fails_when=a secret straddling a line/slot cut leaks its unredacted prefix or suffix in /api/runtime/status; why_new=prior redaction tests used short lines inside byte budgets; seam=none; no_claim=live Colab tunnel output
    def test_colab_runtime_redacts_secrets_before_line_and_byte_budget_truncation(self):
        from h3ref import colab_runtime
        from workbench.server import create_app

        secret = "sk-boundary-secret-ABCDEF1234567890"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text(
                f"VIDEO_PROVIDER=comfyui\nCOMFYUI_API_KEY={secret}\n",
                encoding="utf-8",
            )
            app = create_app(root / ".workbench", env_path)
            self.addCleanup(app.extensions["jobs"].close)
            runtime = app.extensions["colab_runtime"]
            client = app.test_client()

            # 1) Secret straddling MAX_READER_LINE_BYTES in _append_log.
            prefix_len = colab_runtime.MAX_READER_LINE_BYTES - (len(secret) // 2)
            runtime._append_log("A" * prefix_len + secret + "Z" * 16)
            # 2) Secret straddling STATUS_LOG_SLOT_MAX_BYTES suffix cut in _trim_logs_to_byte_budget.
            with mock.patch.object(colab_runtime, "STATUS_LOG_SLOT_MAX_BYTES", 120):
                runtime._slots["primary"].logs.clear()
                runtime._slots["primary"].logs.append("X" * 200 + secret + "Y" * 30)
                with mock.patch.object(colab_runtime, "probe_comfyui", return_value={"online": False, "nodes": []}), \
                     mock.patch.object(colab_runtime, "find_colab_bin", return_value=None):
                    resp = client.get("/api/runtime/status", headers={"X-Workbench": "1"})
            self.assertEqual(resp.status_code, 200)
            body_text = resp.get_data(as_text=True)
            self.assertNotIn("ABCDEF1234567890", body_text)
            self.assertNotIn("sk-boundary-secret", body_text)
            self.assertIn("[REDACTED]", body_text)

    # Value: protects=paused/stopped pending-video job recovery when a segment is terminal_failed; fails_when=terminal_failed segment deadlocks can_continue/resume or hides recovery actions; why_new=prior pending-video tests used succeeded/interrupted jobs without terminal_failed segments; seam=none; no_claim=live provider regeneration
    def test_paused_stopped_pending_video_with_terminal_failed_segment_is_recoverable(self):
        from workbench import jobs as jobs_mod
        from workbench.server import create_app
        from workbench.storyboard import review_status, view as sb_view

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text("RUNNINGHUB_API_KEY=rh-key-12345678\nAPIMART_API_KEY=am-key-12345678\n", encoding="utf-8")
            app = create_app(root / ".workbench", env_path)
            self.addCleanup(app.extensions["jobs"].close)
            jobs = app.extensions["jobs"]
            client = app.test_client()
            headers = {"X-Workbench": "1", "Accept-Language": "en"}

            out = root / "deadlock-film"
            req = self._seed_two_shot_film(out, frames_mode="shot")
            (out / "clips" / "seg2.mp4").write_bytes(b"MP4-SEG2")
            (out / "state.json").write_text(
                json.dumps({
                    "frames": {
                        "s1-1": {"file": str(out / "frames" / "s1-1.png"), "cny": 0.1},
                        "s2-1": {"file": str(out / "frames" / "s2-1.png"), "cny": 0.1},
                    },
                    "segs": {
                        "0": {"zh": "shot 1", "h3": "h3 one", "terminal_failed": True, "error": "moderation"},
                        "1": {"zh": "shot 2", "h3": "h3 two", "file": str(out / "clips" / "seg2.mp4"), "cny": 1.0},
                    },
                }),
                encoding="utf-8",
            )
            # Compute current review version and mark seg 1 dirty.
            rec = {
                "id": "dlk1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-dlk1",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            jobs.records["dlk1"] = rec
            jobs.save(rec)
            # Scenario A: paused after continue_film set redo=[1], reset_applied=False before invalidate_segments ran.
            snap_init = jobs.snapshot("dlk1", include_logs=False)
            rev_ver = snap_init["review"]["version"]
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": rev_ver, "dirty_segments": [1]}),
                encoding="utf-8",
            )
            req.update(operation="pipeline", redo=[1], reset_applied=False)
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")

            snap_a = jobs.snapshot("dlk1", include_logs=False)
            self.assertTrue(snap_a["can_continue"])
            self.assertTrue(snap_a["can_resume_video"])
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(jobs, "launch") as m_launch:
                resp_a = client.post(
                    "/api/jobs/dlk1/continue",
                    headers=headers,
                    json={"approved": True, "review_version": rev_ver},
                )
            self.assertEqual(resp_a.status_code, 200, resp_a.get_data(as_text=True))
            m_launch.assert_called_once()

            # Scenario B: settled to paused after retrieve_only with review.complete=False and pending_video=True.
            rec["status"] = "paused"
            jobs.save(rec)
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": None, "dirty_segments": [1]}),
                encoding="utf-8",
            )
            req.pop("redo", None)
            req.pop("reset_applied", None)
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")

            snap_b = jobs.snapshot("dlk1", include_logs=False)
            self.assertTrue(snap_b["can_continue"])
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(jobs, "launch") as m_launch2:
                resp_b = client.post(
                    "/api/jobs/dlk1/continue",
                    headers=headers,
                    json={"approved": True, "review_version": rev_ver},
                )
            self.assertEqual(resp_b.status_code, 200, resp_b.get_data(as_text=True))
            m_launch2.assert_called_once()

            # And /resume downgrading pipeline -> frames is NOT blocked by stale seg 1 terminal_failed.
            rec["status"] = "paused"
            jobs.save(rec)
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": None, "dirty_segments": [1]}),
                encoding="utf-8",
            )
            with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
                 mock.patch.object(jobs, "launch") as m_launch3:
                resp_res = client.post("/api/jobs/dlk1/resume", headers=headers, json={})
            self.assertEqual(resp_res.status_code, 200, resp_res.get_data(as_text=True))
            m_launch3.assert_called_once()

    # Value: protects=orphan SIGKILL escalation, drain-frame restore on cleanup_failed resolution, and Linux boot_id PID identity; fails_when=orphan stop skips SIGKILL or mixes boot_id/pid_identity across reboots; why_new=prior orphan tests covered SIGTERM-responsive workers without Linux boot_id mocking; seam=none; no_claim=real OS reboot PID recycling
    def test_orphan_sigkill_escalation_drain_restore_cleanup_failed_and_linux_boot_id(self):
        import signal
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "sigkill-orphan"
            (out / "inputs").mkdir(parents=True)

            # A) Lock-verified descendant-only POSIX orphan group escalates SIGTERM -> SIGKILL after lock release.
            if os.name != "nt":
                signals_sent = []
                lock_states = iter(["held", "unlocked", "unlocked", "unlocked", "unlocked", "unlocked"])
                group_alive = {"v": True}

                def _fake_killpg(pgid, sig):
                    signals_sent.append((pgid, sig))
                    if sig == signal.SIGKILL:
                        group_alive["v"] = False

                with mock.patch.object(jobs_mod, "_pid_reused", return_value=False), \
                     mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                     mock.patch.object(jobs_mod, "_posix_group_alive", side_effect=lambda _p: group_alive["v"]), \
                     mock.patch.object(jobs_mod, "probe_worker_lock", side_effect=lambda _d: next(lock_states, "unlocked")), \
                     mock.patch.object(jobs_mod, "_verify_posix_lock_group_ownership", return_value=True), \
                     mock.patch.object(jobs_mod.os, "killpg", side_effect=_fake_killpg), \
                     mock.patch.object(jobs_mod.time, "sleep", return_value=None), \
                     mock.patch.object(jobs_mod.time, "monotonic", side_effect=[0.0, 0.0, 3.0, 3.1, 3.2, 10.0]):
                    jobs_mod._terminate_verified_orphan(42424, "darwin:1:2", out_dir=out)
                self.assertEqual(signals_sent, [(42424, signal.SIGTERM), (42424, signal.SIGKILL)])

            # B) _finalize_run_locked with cleanup_failed=True preserves _restore_operation='frame';
            #    resolution in Jobs.__init__ restores operation='frame'.
            st = root / "st-drain"
            (st / "jobs").mkdir(parents=True)
            out_d = root / "out-drain"
            req_d = self._seed_two_shot_film(out_d)
            req_d.update(operation="pipeline", drain_only=True, drain_no_assemble=True, _restore_operation="frame")
            (out_d / "inputs" / "request.json").write_text(json.dumps(req_d), encoding="utf-8")
            (out_d / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out_d / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")

            runner = jobs_mod.Jobs(root, st)
            self.addCleanup(runner.close)
            rec_d = {
                "id": "drn1", "kind": "film", "demo": False, "output_dir": str(out_d),
                "created_at": "2026-12-02T00:00:00+0000", "status": "failed", "error": "cleanup failed",
                "cleanup_failed": True, "pid": 999993, "lang": "en", "operation": "pipeline", "operation_id": "op-drn1",
            }
            runner.records["drn1"] = rec_d
            rs_d = jobs_mod.RunState("op-drn1")
            runner._run_states["drn1"] = rs_d
            with runner.lock:
                runner._finalize_run_locked("drn1", rec_d, dict(req_d), rs_d, None, cleanup_failed=True)
            req_after_fail = json.loads((out_d / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_after_fail["operation"], "pipeline")
            self.assertEqual(req_after_fail.get("_restore_operation"), "frame")
            self.assertEqual(rec_d["operation"], "pipeline")

            # Now resolve cleanup_failed on restart via Jobs.__init__: must restore operation='frame'.
            with mock.patch.object(jobs_mod, "worker_locked", return_value=False), \
                 mock.patch.object(jobs_mod, "_posix_group_alive", return_value=False), \
                 mock.patch.object(jobs_mod, "process_alive", return_value=False):
                runner2 = jobs_mod.Jobs(root, st)
            self.addCleanup(runner2.close)
            req_after_resolve = json.loads((out_d / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_after_resolve["operation"], "frame")
            self.assertNotIn("_restore_operation", req_after_resolve)
            self.assertNotIn("drain_only", req_after_resolve)
            self.assertEqual(runner2.records["drn1"]["operation"], "frame")

            # C) Linux capture_process_identity includes boot_id so cross-reboot PID+tick collisions differ.
            if os.name != "nt":
                stat_line = "123 (python) S " + " ".join(["0"] * 18 + ["424242"]) + "\n"
                boot_val = {"v": "boot-uuid-1\n"}
                orig_path = jobs_mod.Path

                class _FakeProcPath:
                    def __init__(self, p):
                        self._p = str(p)

                    def is_file(self):
                        return self._p in ("/proc/123/stat", "/proc/sys/kernel/random/boot_id")

                    def read_text(self, **kw):
                        return stat_line if self._p == "/proc/123/stat" else boot_val["v"]

                with mock.patch.object(jobs_mod, "Path", side_effect=lambda p: _FakeProcPath(p) if str(p).startswith("/proc/") else orig_path(p)):
                    id1 = jobs_mod.capture_process_identity(123)
                    boot_val["v"] = "boot-uuid-2\n"
                    id2 = jobs_mod.capture_process_identity(123)
                self.assertEqual(id1, "linux:boot-uuid-1:424242")
                self.assertEqual(id2, "linux:boot-uuid-2:424242")
                self.assertNotEqual(id1, id2)

            # D) _spawn_orphan_stop_recovery runs _wait_submission_unknown_grace before _terminate_verified_orphan.
            order = []
            rs_orph = jobs_mod.RunState("op-og1")
            runner2.records["og1"] = {
                "id": "og1", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "stopping", "error": None,
                "pid": 88881, "pid_identity": "darwin:1:2", "lang": "en", "operation": "pipeline", "operation_id": "op-og1",
            }
            runner2._run_states["og1"] = rs_orph
            with mock.patch.object(runner2, "_wait_submission_unknown_grace", side_effect=lambda *a, **kw: order.append("grace")), \
                 mock.patch.object(jobs_mod, "_terminate_verified_orphan", side_effect=lambda *a, **kw: order.append("term")):
                runner2._spawn_orphan_stop_recovery("og1", "op-og1", 88881, "darwin:1:2", str(out), rs_orph)
                self.assertTrue(rs_orph.event.wait(timeout=3.0))
            self.assertEqual(order, ["grace", "term"])

    # Value: protects=delete failing closed on unreadable/symlink worker.lock and shutdown preserving stopping idempotency; fails_when=chmod 000/symlink worker.lock allows delete or shutdown drops stopping operation_id replay; why_new=prior delete tests only mocked open_safe_posix_worker_lock on archived succeeded jobs; seam=none; no_claim=Windows ACL enforcement
    def test_delete_unreadable_or_symlink_worker_lock_fails_closed_and_shutdown_stopping_preserves_idempotency(self):
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st = root / "st-del"
            (st / "jobs").mkdir(parents=True)
            runner = jobs_mod.Jobs(root, st)
            self.addCleanup(runner.close)

            # A) POSIX chmod 000 worker.lock with active flock on paused job + symlink worker.lock fail closed on delete().
            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
                import fcntl

                out_lk = root / "locked-000"
                (out_lk / "inputs").mkdir(parents=True)
                lk = out_lk / "inputs" / "worker.lock"
                lk.write_bytes(b"")
                rec_lk = {
                    "id": "lk000", "kind": "one", "demo": False, "output_dir": str(out_lk),
                    "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                    "lang": "en", "operation": "pipeline", "operation_id": "op-lk0",
                    "has_unsettled_tasks": False, "state_unreadable": False,
                }
                runner.records["lk000"] = rec_lk
                runner.save(rec_lk)
                fd = os.open(str(lk), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.chmod(lk, 0o000)
                    try:
                        with self.assertRaises(jobs_mod.JobControlStateError) as e1:
                            runner.delete("lk000")
                        self.assertEqual(e1.exception.key, "job_delete_active")
                        with self.assertRaises(jobs_mod.JobControlStateError) as e2:
                            runner.delete("lk000", force=True, acknowledge_unsettled=True)
                        self.assertEqual(e2.exception.key, "job_delete_active")
                    finally:
                        os.chmod(lk, 0o600)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)

                out_sym = root / "sym-lock"
                (out_sym / "inputs").mkdir(parents=True)
                target_f = root / "outside-target.txt"
                target_f.write_text("x", encoding="utf-8")
                (out_sym / "inputs" / "worker.lock").symlink_to(target_f)
                rec_sym = {
                    "id": "lksym1", "kind": "one", "demo": False, "output_dir": str(out_sym),
                    "created_at": "2026-12-02T00:00:01+0000", "status": "succeeded", "error": None,
                    "lang": "en", "operation": "pipeline", "operation_id": "op-lks",
                    "has_unsettled_tasks": False, "state_unreadable": False,
                }
                runner.records["lksym1"] = rec_sym
                runner.save(rec_sym)
                with self.assertRaises(jobs_mod.JobControlStateError) as e3:
                    runner.delete("lksym1", force=True, acknowledge_unsettled=True)
                self.assertEqual(e3.exception.key, "job_delete_active")

            # B) Server shutdown (self.closing=True) settles status='stopping' to 'stopped' so /stop replay stays idempotent.
            out_cls = root / "close-stop"
            (out_cls / "inputs").mkdir(parents=True)
            rec_cls = {
                "id": "clsst1", "kind": "one", "demo": True, "output_dir": str(out_cls),
                "created_at": "2026-12-02T00:00:02+0000", "status": "stopping", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-clsst1",
            }
            runner.records["clsst1"] = rec_cls
            runner.save(rec_cls)
            rs_cls = jobs_mod.RunState("op-clsst1")
            runner._run_states["clsst1"] = rs_cls
            runner.closing = True
            runner.run(rec_cls, {"kind": "one", "demo": True, "output_dir": str(out_cls)}, {}, rs_cls)
            self.assertEqual(rec_cls["status"], "stopped")
            code_replay, snap_replay = runner.stop("clsst1", operation_id="op-clsst1", wait_seconds=0)
            self.assertEqual(code_replay, 200)
            self.assertEqual(snap_replay["status"], "stopped")

            # C) Crashed running job replays persisted <id>.log alerts on Jobs.__init__ startup.
            st_log = root / "st-logreplay"
            (st_log / "jobs").mkdir(parents=True)
            out_lr = root / "out-lr"
            (out_lr / "inputs").mkdir(parents=True)
            (out_lr / "state.json").write_text(json.dumps({}), encoding="utf-8")
            (st_log / "jobs" / "lr1.json").write_text(
                json.dumps({
                    "id": "lr1", "kind": "one", "demo": False, "output_dir": str(out_lr),
                    "created_at": "2026-12-02T00:00:03+0000", "status": "running", "pid": None,
                    "lang": "en", "operation": "pipeline", "operation_id": "op-lr1",
                    "log_alert_seq": 0, "log_alert_counts": {"warn": 0, "error": 0},
                }),
                encoding="utf-8",
            )
            (st_log / "jobs" / "lr1.log").write_text(
                "[WARN] transient slow node\n[ERROR] upstream timeout\n",
                encoding="utf-8",
            )
            runner_lr = jobs_mod.Jobs(root, st_log)
            self.addCleanup(runner_lr.close)
            self.assertEqual(runner_lr.records["lr1"]["log_alert_counts"], {"warn": 1, "error": 1})
            self.assertEqual(runner_lr.records["lr1"]["log_alert_seq"], 2)

    # Value: protects=comfy.submit honoring should_pause at HTTP layer and minor server/jobs hardening guards; fails_when=comfy.submit ignores pause during upload/request or server hardening regressions recur; why_new=prior comfy pause tests mocked submit instead of exercising http.request pause wiring; seam=none; no_claim=live ComfyUI network requests
    def test_comfy_submit_honors_pause_at_http_layer_and_minor_hardening_guards(self):
        from h3ref import comfy, control, http as h3_http
        from workbench import jobs as jobs_mod
        from workbench.server import create_app

        # A) comfy.submit_with_retry forwards should_pause into http.request before transport opens.
        calls = {"n": 0}
        rec_states = []

        def _flip_on_third():
            calls["n"] += 1
            return calls["n"] >= 3

        with mock.patch.object(comfy, "_resolve_endpoint", return_value=("http://127.0.0.1:8188", "")), \
             mock.patch.object(
                 h3_http,
                 "_open_fn",
                 return_value=mock.Mock(side_effect=AssertionError("must not send HTTP after pause")),
             ):
            with self.assertRaises(control.JobPaused):
                comfy.submit_with_retry(
                    {"1": {}},
                    lambda _m: None,
                    record_submission=lambda unknown: rec_states.append(unknown),
                    should_pause=_flip_on_third,
                )
        self.assertEqual(rec_states, [True, False])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text("RUNNINGHUB_API_KEY=rh-key-12345678\nAPIMART_API_KEY=am-key-12345678\n", encoding="utf-8")
            app = create_app(root / ".workbench", env_path)
            self.addCleanup(app.extensions["jobs"].close)
            jobs = app.extensions["jobs"]
            client = app.test_client()
            headers = {"X-Workbench": "1", "Accept-Language": "en"}

            # B) Settled summaries() (_persisted_summary_from_record) and _safe_control_snapshot omit state_seeded.
            out_s = root / "seeded-sum"
            (out_s / "inputs").mkdir(parents=True)
            (out_s / "state.json").write_text(json.dumps({}), encoding="utf-8")
            rec_s = {
                "id": "seed1", "kind": "one", "demo": False, "output_dir": str(out_s),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-s1",
                "title": "Seeded", "progress_summary": {"frames": 0, "frames_total": 0, "clips": 0, "clips_total": 1},
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["seed1"] = rec_s
            jobs.save(rec_s)
            sum_s = {s["id"]: s for s in jobs.summaries()}["seed1"]
            self.assertNotIn("state_seeded", sum_s)
            with mock.patch.object(jobs, "snapshot", side_effect=OSError("forced fallback")):
                fb = jobs._safe_control_snapshot("seed1", rec_s)
            self.assertNotIn("state_seeded", fb)

            # C) character_reference & frame_reference return 400 (not 500) on '{}' request.json or '[]' frame-edit.json.
            out_ref = root / "bad-refs"
            self._seed_two_shot_film(out_ref)
            rec_ref = {
                "id": "ref1", "kind": "film", "demo": False, "output_dir": str(out_ref),
                "created_at": "2026-12-02T00:00:01+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-r1",
            }
            jobs.records["ref1"] = rec_ref
            jobs.save(rec_ref)
            (out_ref / "inputs" / "frame-edit.json").write_text("[]", encoding="utf-8")
            r_fe_arr = client.get("/api/jobs/ref1/frames/s1-1/references/0", headers=headers)
            self.assertEqual(r_fe_arr.status_code, 400)
            (out_ref / "inputs" / "request.json").write_text("{}", encoding="utf-8")
            r_ch_empty = client.get("/api/jobs/ref1/characters/0", headers=headers)
            r_fr_empty = client.get("/api/jobs/ref1/frames/s1-1/references/0", headers=headers)
            self.assertEqual(r_ch_empty.status_code, 400)
            self.assertEqual(r_fr_empty.status_code, 400)

            # D) kind='one' with clip.mp4 present but cny=None returns recovery_action='retrieve_only'.
            out_one = root / "one-nocny"
            (out_one / "inputs").mkdir(parents=True)
            (out_one / "clip.mp4").write_bytes(b"MP4-DATA")
            (out_one / "inputs" / "request.json").write_text(
                json.dumps({"kind": "one", "demo": False, "prompt": "hi", "output_dir": str(out_one), "lang": "en"}),
                encoding="utf-8",
            )
            (out_one / "state.json").write_text(
                json.dumps({"task": "rh-one-1", "provider": "runninghub"}),
                encoding="utf-8",
            )
            rec_one = {
                "id": "one1", "kind": "one", "demo": False, "output_dir": str(out_one),
                "created_at": "2026-12-02T00:00:02+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-one1",
            }
            jobs.records["one1"] = rec_one
            jobs.save(rec_one)
            snap_one = jobs.snapshot("one1", include_logs=False)
            self.assertTrue(snap_one["has_unsettled_tasks"])
            self.assertEqual(snap_one["recovery_action"], "retrieve_only")

            # E) Windows open-folder absolutizes relative output_dir before _has_unsafe_windows_reparse_ancestor.
            import workbench.server as srv_mod

            seen_paths = []
            rec_rel = {
                "id": "relwin1", "kind": "one", "demo": False, "output_dir": "relative/job/dir",
                "created_at": "2026-12-02T00:00:03+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-rw1",
            }
            jobs.records["relwin1"] = rec_rel
            with mock.patch.object(srv_mod.os, "name", "nt"), \
                 mock.patch.object(srv_mod, "_has_unsafe_windows_reparse_ancestor", side_effect=lambda p: seen_paths.append(p) or True):
                r_win = client.post("/api/jobs/relwin1/open-folder", headers=headers)
            self.assertEqual(r_win.status_code, 400)
            self.assertEqual(len(seen_paths), 1)
            self.assertEqual(
                str(seen_paths[0]).replace("\\", "/"),
                os.path.abspath("relative/job/dir").replace("\\", "/"),
            )

            # F) Pass 1 deferred matrix cell: frames x reject -> 400 review_request, review.json unconfirmed, no launch.
            out_rej = root / "frames-reject"
            req_rej = self._seed_two_shot_film(out_rej)
            req_rej["operation"] = "frames"
            (out_rej / "inputs" / "request.json").write_text(json.dumps(req_rej), encoding="utf-8")
            (out_rej / "state.json").write_text(
                json.dumps({
                    "frames": {
                        "s1-1": {"file": str(out_rej / "frames" / "s1-1.png"), "cny": 0.1},
                        "s2-1": {"file": str(out_rej / "frames" / "s2-1.png"), "cny": 0.1},
                    },
                    "segs": {},
                }),
                encoding="utf-8",
            )
            rec_rej = {
                "id": "rej1", "kind": "film", "demo": False, "output_dir": str(out_rej),
                "created_at": "2026-12-02T00:00:04+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-rej1",
            }
            jobs.records["rej1"] = rec_rej
            jobs.save(rec_rej)
            snap_rej = jobs.snapshot("rej1", include_logs=False)
            self.assertTrue(snap_rej["can_continue"])
            from workbench.i18n import InputError

            with mock.patch.object(jobs, "launch") as m_launch_rej:
                r_rej = client.post(
                    "/api/jobs/rej1/continue",
                    headers=headers,
                    json={"approved": False, "review_version": snap_rej["review"]["version"]},
                )
                with self.assertRaises(InputError) as e_rej:
                    jobs.continue_film("rej1", {}, {"approved": False, "review_version": snap_rej["review"]["version"]})
            self.assertEqual(r_rej.status_code, 400)
            self.assertTrue(r_rej.get_json().get("error"))
            self.assertEqual(e_rej.exception.key, "review_request")
            m_launch_rej.assert_not_called()
            rev_file = out_rej / "inputs" / "review.json"
            if rev_file.is_file():
                self.assertFalse(json.loads(rev_file.read_text(encoding="utf-8")).get("confirmed_version"))


class ShipStep7FinalAuditGapsTest(unittest.TestCase):
    """Focused Step 7 audit gap tests for control atomic writes, http.request retry pause, and drain_only trycloudflare relocation."""

    # Value: protects=h3ref/control.py atomic_write_text_safe and atomic_write_json_safe against symlink parent/target/TOCTOU overwrite and orphaned .tmp leaks on replace failure; fails_when=symlink parent or target is overwritten, target replaced by symlink before atomic_replace succeeds, or failed atomic_replace leaves sibling .tmp files behind; why_new=no existing test invokes atomic_write_text_safe or atomic_write_json_safe directly on symlink parent/target/TOCTOU or atomic_replace OSError; seam=none; no_claim=Windows NTFS reparse-point kernel races (POSIX symlink subtests skipped on nt)
    def test_atomic_write_text_and_json_safe_reject_symlinks_and_clean_tmp_on_error(self):
        from h3ref import control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_dir = root / "work"
            target_dir.mkdir()

            # 1. Normal write succeeds atomically and leaves zero leftover .tmp files.
            normal_file = target_dir / "state.json"
            control.atomic_write_json_safe(normal_file, {"ok": True, "n": 1})
            self.assertEqual(json.loads(normal_file.read_text(encoding="utf-8")), {"ok": True, "n": 1})
            self.assertEqual([p.name for p in target_dir.iterdir()], ["state.json"])

            # 2. Failure during atomic replace unlinks the unique sibling .tmp file and preserves original content.
            replace_patch = (
                mock.patch.object(control.os, "replace", side_effect=OSError("EXDEV"))
                if control._supports_posix_dir_fd_ops()
                else mock.patch.object(control.config, "atomic_replace", side_effect=OSError("EXDEV"))
            )
            with replace_patch:
                with self.assertRaises(OSError):
                    control.atomic_write_text_safe(normal_file, '{"ok": false}')
            self.assertEqual(json.loads(normal_file.read_text(encoding="utf-8")), {"ok": True, "n": 1})
            self.assertEqual([p.name for p in target_dir.iterdir()], ["state.json"])

            if os.name != "nt":
                outside = root / "outside.txt"
                outside.write_text("KEEP_OUTSIDE", encoding="utf-8")

                # 3. Pre-existing symlink target is refused without modifying outside file or leaving .tmp files.
                sym_target = target_dir / "sym-target.json"
                os.symlink(outside, sym_target)
                with self.assertRaises(OSError):
                    control.atomic_write_json_safe(sym_target, {"clobber": True})
                self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP_OUTSIDE")
                self.assertFalse(any(p.name.endswith(".tmp") for p in target_dir.iterdir()))

                # 4. Symlinked parent directory is refused without creating files in the target dir.
                real_dir = root / "real-parent"
                real_dir.mkdir()
                sym_parent = root / "sym-parent"
                os.symlink(real_dir, sym_parent)
                with self.assertRaises(OSError):
                    control.atomic_write_text_safe(sym_parent / "child.txt", "nope")
                self.assertEqual(list(real_dir.iterdir()), [])

                # 5. TOCTOU: target swapped to symlink right before replace is caught and .tmp is unlinked.
                toctou_target = target_dir / "toctou.txt"
                if control._supports_posix_dir_fd_ops():
                    real_lstat = os.lstat
                    lstat_calls = {"n": 0}

                    def _swap_before_replace_dirfd(path_obj, *args, **kwargs):
                        if str(path_obj) == toctou_target.name and kwargs.get("dir_fd") is not None:
                            lstat_calls["n"] += 1
                            if lstat_calls["n"] == 2:
                                os.symlink(outside, toctou_target)
                        return real_lstat(path_obj, *args, **kwargs)

                    with mock.patch.object(control.os, "lstat", side_effect=_swap_before_replace_dirfd):
                        with self.assertRaises(OSError):
                            control.atomic_write_text_safe(toctou_target, "NEW_DATA")
                else:
                    real_is_reparse = control.is_reparse_or_symlink
                    calls = {"n": 0}

                    def _swap_before_replace(path_obj):
                        if Path(path_obj) == toctou_target:
                            calls["n"] += 1
                            if calls["n"] == 2:
                                os.symlink(outside, toctou_target)
                        return real_is_reparse(path_obj)

                    with mock.patch.object(control, "is_reparse_or_symlink", side_effect=_swap_before_replace):
                        with self.assertRaises(OSError):
                            control.atomic_write_text_safe(toctou_target, "NEW_DATA")
                self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP_OUTSIDE")
                self.assertFalse(any(p.name.endswith(".tmp") for p in target_dir.iterdir()))

    # Value: protects=h3ref/http.py request(tries>1, should_pause=...) interruptible retry backoff and JobPaused propagation; fails_when=http.request sleeps full 4s backoff instead of 1s interruptible slices, retries after pause, or catches JobPaused inside except Exception; why_new=existing tests only call http.request with tries=1 via comfy.submit or test http.upload retry backoff, never http.request(..., tries=3, should_pause=...); seam=none; no_claim=real TCP socket cancellation mid-read (mocked _open_fn and time.sleep)
    def test_http_request_retry_backoff_interrupts_on_pause_and_propagates_job_paused(self):
        from h3ref import control

        # 1. Transient HTTP 503 enters sleep_interruptible(4, step=1.0) and aborts before attempt 2 when pause activates.
        attempts = {"n": 0}
        sleeps = []
        paused = {"flag": False}

        def _fake_open_503(req, timeout=None):
            attempts["n"] += 1
            raise http.urllib.error.HTTPError(
                req.full_url, 503, "Service Unavailable", hdrs=None, fp=io.BytesIO(b"upstream busy")
            )

        def _fake_sleep(sec):
            sleeps.append(sec)
            if len(sleeps) >= 2:
                paused["flag"] = True

        with mock.patch.object(http, "_open_fn", return_value=_fake_open_503), \
             mock.patch.object(http.time, "sleep", side_effect=_fake_sleep):
            with self.assertRaises(control.JobPaused):
                http.request(
                    "https://api.example.invalid/v1/chat/completions",
                    "test-key",
                    {"model": "m"},
                    tries=3,
                    should_pause=lambda: paused["flag"],
                )
        self.assertEqual(attempts["n"], 1)
        self.assertEqual(sleeps, [1.0, 1.0])

        # 2. JobPaused raised inside open_fn propagates directly without retry or RuntimeError wrapping.
        open_calls = {"n": 0}

        def _fake_open_paused(req, timeout=None):
            open_calls["n"] += 1
            raise control.JobPaused("paused mid-open")

        with mock.patch.object(http, "_open_fn", return_value=_fake_open_paused), \
             mock.patch.object(http.time, "sleep", side_effect=AssertionError("must not sleep after JobPaused")):
            with self.assertRaises(control.JobPaused):
                http.request(
                    "https://api.example.invalid/v1/chat/completions",
                    "test-key",
                    {"model": "m"},
                    tries=3,
                    should_pause=lambda: False,
                )
        self.assertEqual(open_calls["n"], 1)

    # Value: protects=h3ref/film.py _relocate_trycloudflare_endpoint and h3ref.py cmd_one ComfyUI trycloudflare relocation under drain_only with invalid COMFYUI_PRESET while enforcing comfyui_key_fp on removed endpoints; fails_when=drain_only crashes with ValueError on invalid COMFYUI_PRESET during relocation, fails to persist relocated comfyui_url, or polls a removed endpoint with a mismatched comfyui_key_fp; why_new=prior drain_only ComfyUI test used invalid COMFYUI_URL (empty cur_urls) so relocation loop never ran, and prior trycloudflare relocation tests used valid config without drain_only; seam=none; no_claim=live cloudflared/ComfyUI HTTP traffic (mocked comfy.has_task/poll/download)
    def test_drain_only_trycloudflare_relocation_survives_broken_preset_and_enforces_key_fp(self):
        import importlib.util
        from h3ref import control

        old_url = "https://old-tunnel.trycloudflare.com"
        new_url = "https://new-tunnel.trycloudflare.com"
        good_key = "goodkey"
        good_fp = comfy.key_fingerprint(good_key)
        broken_preset_env = {
            "VIDEO_PROVIDER": "comfyui",
            "COMFYUI_URL": new_url,
            "COMFYUI_PRESET": "broken",
            "COMFYUI_API_KEY": good_key,
        }

        def _fake_download(url, dest, **kw):
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"RELOCATED-MP4")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=4)
            for idx, shot in enumerate(script["shots"]):
                shot["start"] = idx * 6.0
                shot["end"] = (idx + 1) * 6.0
            segs = film.plan(script["shots"])
            pics = {s["idx"]: film.refs(script, s, "none") for s in segs}

            # 1. film.stage_generate(..., drain_only=True) relocates rotated trycloudflare URL despite broken preset.
            out_film = root / "film-reloc"
            fjob = film.Job(out_film)
            fjob.put("segs", "0", task="cf-reloc-seg1", provider="comfyui", comfyui_url=old_url, comfyui_key_fp=good_fp, h3="h3")
            polled_urls = []

            def _fake_poll(tid, **kw):
                polled_urls.append(kw.get("base_url"))
                return {"state": "done", "url": "https://example.invalid/s1.mp4", "cny": 0.0, "run_seconds": 6}

            with mock.patch.dict(os.environ, broken_preset_env, clear=False), \
                 mock.patch.object(comfy, "has_task", side_effect=lambda tid, base_url=None: tid == "cf-reloc-seg1" and base_url == new_url) as m_has, \
                 mock.patch.object(comfy, "poll", side_effect=_fake_poll), \
                 mock.patch.object(comfy, "download", side_effect=_fake_download), \
                 mock.patch.object(media, "duration", return_value=6.0), \
                 mock.patch.object(media, "last_frame"):
                with self.assertRaises(control.JobPaused):
                    film.stage_generate(fjob, script, segs, pics, "none", drain_only=True)
            m_has.assert_called_once_with("cf-reloc-seg1", base_url=new_url)
            self.assertEqual(polled_urls, [new_url])
            self.assertEqual(fjob.state["segs"]["0"]["comfyui_url"], new_url)
            self.assertTrue((out_film / "clips" / "seg1.mp4").is_file())

            # 2. If rotated tunnel does not own the task, falling back to removed old_url with mismatched comfyui_key_fp refuses polling.
            out_bad_fp = root / "film-reloc-bad-fp"
            fjob_bad = film.Job(out_bad_fp)
            fjob_bad.put("segs", "0", task="cf-bad-fp", provider="comfyui", comfyui_url=old_url, comfyui_key_fp="wrong-fp", h3="h3")
            with mock.patch.dict(os.environ, broken_preset_env, clear=False), \
                 mock.patch.object(comfy, "has_task", return_value=False) as m_has_miss, \
                 mock.patch.object(comfy, "poll", side_effect=AssertionError("must not poll removed endpoint with mismatched key_fp")):
                with self.assertRaisesRegex(RuntimeError, "removed ComfyUI endpoint"):
                    film.stage_generate(fjob_bad, script, segs, pics, "none", drain_only=True)
            m_has_miss.assert_called_once_with("cf-bad-fp", base_url=new_url)

            # 3. h3ref.cmd_one with H3_DRAIN_ONLY=1 relocates rotated trycloudflare URL despite broken preset & missing ref image.
            spec = importlib.util.spec_from_file_location("h3ref_cli_reloc_drain", ROOT / "h3ref.py")
            cli_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli_mod)
            out_one = root / "one-reloc"
            out_one.mkdir(parents=True)
            (out_one / "state.json").write_text(json.dumps({
                "task": "cf-reloc-one", "provider": "comfyui",
                "comfyui_url": old_url, "comfyui_key_fp": good_fp,
            }), encoding="utf-8")
            args = mock.Mock(
                out=str(out_one), prompt=str(root / "missing.txt"), image=[str(root / "deleted.png")],
                seconds=5, aspect="9:16", seed=1, check=False,
            )
            one_polled = []

            def _fake_one_poll(tid, **kw):
                one_polled.append(kw.get("base_url"))
                return {"state": "done", "url": "https://example.invalid/one.mp4", "cny": 0.0, "run_seconds": 5}

            with mock.patch.dict(os.environ, {**broken_preset_env, "H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(cli_mod.comfy, "has_task", side_effect=lambda tid, base_url=None: tid == "cf-reloc-one" and base_url == new_url) as m_has_one, \
                 mock.patch.object(cli_mod.comfy, "poll", side_effect=_fake_one_poll), \
                 mock.patch.object(cli_mod.comfy, "download", side_effect=_fake_download), \
                 mock.patch.object(cli_mod.media, "duration", return_value=5.0):
                cli_mod.cmd_one(args)
            m_has_one.assert_called_once_with("cf-reloc-one", base_url=new_url)
            self.assertEqual(one_polled, [new_url])
            saved_one = json.loads((out_one / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_one["comfyui_url"], new_url)
            self.assertTrue((out_one / "clip.mp4").is_file())


class ShipPass1SecurityLockAndRequestPinningRegressionsTest(unittest.TestCase):
    """Red-first regressions for Step 9 Pass 1 CRITICAL security & red-team findings."""

    # Value: protects=workbench/jobs.py Jobs.delete() POSIX active-worker lock guard against chmod 000 or symlinked out_dir/inputs failing open; fails_when=Path.exists()/is_dir() swallows EACCES on worker.lock or skips lock block on symlinked inputs/ allowing deletion of a job with a live flock; why_new=prior delete tests chmodded worker.lock itself or out_dir, never chmod 000 inputs/ with active flock or symlinked inputs/ without worker.lock; seam=none; no_claim=Windows NTFS ACLs (POSIX chmod/symlink/flock only)
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root chmod/symlink/flock test")
    def test_delete_fails_closed_on_chmod000_and_symlinked_inputs(self):
        import fcntl
        from workbench.jobs import JobControlStateError, Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            # 1. Live flock under chmod 000 out_dir/inputs on paused kind='one' (pid=None) must block both unforced and forced delete.
            out_a = root / "jobs" / "chmod-inputs"
            (out_a / "inputs").mkdir(parents=True)
            (out_a / "state.json").write_text("{}", encoding="utf-8")
            lock_file = out_a / "inputs" / "worker.lock"
            lock_file.write_bytes(b"")
            rec_a = {
                "id": "del_ch000", "kind": "one", "demo": False, "output_dir": str(out_a),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-ch000",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["del_ch000"] = rec_a
            jobs.save(rec_a)

            lfd = os.open(str(lock_file), os.O_RDWR)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.chmod(out_a / "inputs", 0o000)
                try:
                    with self.assertRaises(JobControlStateError) as e1:
                        jobs.delete("del_ch000")
                    self.assertEqual(e1.exception.key, "job_delete_active")
                    with self.assertRaises(JobControlStateError) as e2:
                        jobs.delete("del_ch000", force=True, acknowledge_unsettled=True)
                    self.assertEqual(e2.exception.key, "job_delete_active")
                finally:
                    os.chmod(out_a / "inputs", 0o700)
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)

            # 2. Symlinked out_dir/inputs without worker.lock on kind='one' must fail closed (never skip lock block).
            out_b = root / "jobs" / "sym-inputs"
            out_b.mkdir(parents=True)
            (out_b / "state.json").write_text("{}", encoding="utf-8")
            external_empty = root / "external-empty"
            external_empty.mkdir()
            os.symlink(external_empty, out_b / "inputs")
            rec_b = {
                "id": "del_syminp", "kind": "one", "demo": False, "output_dir": str(out_b),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-syminp",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["del_syminp"] = rec_b
            jobs.save(rec_b)
            with self.assertRaises(JobControlStateError) as e3:
                jobs.delete("del_syminp")
            self.assertEqual(e3.exception.key, "job_delete_active")
            with self.assertRaises(JobControlStateError) as e4:
                jobs.delete("del_syminp", force=True, acknowledge_unsettled=True)
            self.assertEqual(e4.exception.key, "job_delete_active")

            # 3. Positive guard: read-only 0o555 inputs/ with confirmed-absent worker.lock on clean succeeded job still deletes.
            out_ro = root / "jobs" / "ro-archive"
            (out_ro / "inputs").mkdir(parents=True)
            (out_ro / "state.json").write_text("{}", encoding="utf-8")
            rec_ro = {
                "id": "del_ro_ok", "kind": "one", "demo": False, "output_dir": str(out_ro),
                "created_at": "2026-12-02T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-ro",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["del_ro_ok"] = rec_ro
            jobs.save(rec_ro)
            os.chmod(out_ro / "inputs", 0o555)
            try:
                res = jobs.delete("del_ro_ok")
                self.assertTrue(res["deleted"])
            finally:
                os.chmod(out_ro / "inputs", 0o700)

    # Value: protects=workbench/jobs.py Jobs.delete() POSIX active-worker lock guard when dir_state == 'unreadable' (symlinked out_dir or chmod 000 parent dir); fails_when=delete() skips the POSIX lock check on dir_state == 'unreadable' allowing force+ack delete of paused/unsettled/symlinked jobs or unforced delete of demo jobs; why_new=prior unreadable out_dir tests only checked unforced delete on succeeded live jobs, never force+ack on paused/symlinked out_dir or unforced delete on demo jobs; seam=none; no_claim=Windows NTFS junctions/ACLs (POSIX chmod/symlink/flock only)
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root chmod/symlink/flock test")
    def test_delete_fails_closed_when_output_dir_is_symlink_or_parent_chmod000(self):
        import fcntl
        from workbench.jobs import JobControlStateError, Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            # 1. Symlinked out_dir pointing to real dir with held flock must refuse even force+ack on paused/succeeded/demo.
            real_out = root / "real-out"
            (real_out / "inputs").mkdir(parents=True)
            (real_out / "state.json").write_text("{}", encoding="utf-8")
            lock_f = real_out / "inputs" / "worker.lock"
            lock_f.write_bytes(b"")
            sym_out = root / "sym-out"
            os.symlink(real_out, sym_out)

            rec_sym = {
                "id": "del_symout", "kind": "one", "demo": False, "output_dir": str(sym_out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-symout",
                "has_unsettled_tasks": True, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["del_symout"] = rec_sym
            jobs.save(rec_sym)

            rec_demo_sym = {
                "id": "del_demosym", "kind": "one", "demo": True, "output_dir": str(sym_out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-demosym",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            jobs.records["del_demosym"] = rec_demo_sym
            jobs.save(rec_demo_sym)

            lfd = os.open(str(lock_f), os.O_RDWR)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(JobControlStateError) as e1:
                    jobs.delete("del_symout", force=True, acknowledge_unsettled=True)
                self.assertEqual(e1.exception.key, "job_delete_active")
                with self.assertRaises(JobControlStateError) as e2:
                    jobs.delete("del_demosym")
                self.assertEqual(e2.exception.key, "job_delete_active")
                with self.assertRaises(JobControlStateError) as e3:
                    jobs.delete("del_demosym", force=True, acknowledge_unsettled=True)
                self.assertEqual(e3.exception.key, "job_delete_active")
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)

            # 2. chmod 000 parent dir hiding out_dir with held flock blocks force+ack on paused job AND unforced demo job.
            parent_dir = root / "sealed-parent"
            child_out = parent_dir / "job-dir"
            (child_out / "inputs").mkdir(parents=True)
            (child_out / "state.json").write_text("{}", encoding="utf-8")
            p_lock = child_out / "inputs" / "worker.lock"
            p_lock.write_bytes(b"")

            rec_p = {
                "id": "del_pch0", "kind": "one", "demo": False, "output_dir": str(child_out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-pch0",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["del_pch0"] = rec_p
            jobs.save(rec_p)

            rec_demo_p = {
                "id": "del_demop", "kind": "one", "demo": True, "output_dir": str(child_out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-demop",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }
            jobs.records["del_demop"] = rec_demo_p
            jobs.save(rec_demo_p)

            pfd = os.open(str(p_lock), os.O_RDWR)
            try:
                fcntl.flock(pfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.chmod(parent_dir, 0o000)
                try:
                    with self.assertRaises(JobControlStateError) as e4:
                        jobs.delete("del_pch0", force=True, acknowledge_unsettled=True)
                    self.assertEqual(e4.exception.key, "job_delete_active")
                    with self.assertRaises(JobControlStateError) as e5:
                        jobs.delete("del_demop")
                    self.assertEqual(e5.exception.key, "job_delete_active")
                finally:
                    os.chmod(parent_dir, 0o700)
            finally:
                fcntl.flock(pfd, fcntl.LOCK_UN)
                os.close(pfd)

    # Value: protects=workbench/jobs.py request.json validation and pinning of output_dir/kind/demo across _snapshot, edit_frame, continue_film, start_video_operation, resume, restart, and _sync_completed_outputs_on_zero_exit; fails_when=tampered inputs/request.json redirecting output_dir to another job or flipping demo/kind reads foreign state, writes segment/frame edits into the foreign directory, or spawns a worker against the untrusted directory; why_new=prior pinning tests only covered workbench/server.py reference endpoints, never workbench/jobs.py lifecycle loaders or restart(); seam=none; no_claim=OS-level filesystem compromise of .workbench/jobs/<id>.json itself
    def test_tampered_request_output_dir_and_demo_cannot_escape_job_record(self):
        from workbench.i18n import InputError
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            out_a = root / "jobs" / "jobA"
            out_b = root / "jobs" / "jobB"
            for d in (out_a, out_b):
                (d / "inputs").mkdir(parents=True)
                (d / "frames").mkdir()
                (d / "clips").mkdir()
                (d / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                (d / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": "v1", "dirty_segments": []}), encoding="utf-8")

            film_doc = _sample_film(root, shots=1)
            for d in (out_a, out_b):
                (d / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            base_req_a = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out_a), "film": film_doc,
            }
            base_req_b = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out_b), "film": film_doc,
            }
            (out_a / "inputs" / "request.json").write_text(json.dumps(base_req_a), encoding="utf-8")
            (out_b / "inputs" / "request.json").write_text(json.dumps(base_req_b), encoding="utf-8")
            (out_b / "clips" / "seg1.mp4").write_bytes(b"JOB_B_PAID_CLIP")

            rec_a = {
                "id": "jobA", "kind": "film", "demo": False, "output_dir": str(out_a),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-a",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["jobA"] = rec_a
            jobs.save(rec_a)

            # Baseline: untampered jobA snapshot is readable and loads its own storyboard.
            clean_snap_a = jobs.snapshot("jobA", include_logs=False)
            self.assertFalse(clean_snap_a.get("state_unreadable"))
            self.assertEqual(len(clean_snap_a.get("storyboard") or []), 1)

            # Tamper jobA/inputs/request.json to point output_dir at jobB!
            tampered_req_a = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out_b), "film": film_doc,
            }
            (out_a / "inputs" / "request.json").write_text(json.dumps(tampered_req_a), encoding="utf-8")

            # 1. _snapshot marks state_unreadable=True, blocks resume, and never loads jobB state/storyboard.
            snap_a = jobs.snapshot("jobA", include_logs=False)
            self.assertTrue(snap_a.get("state_unreadable"))
            self.assertFalse(snap_a.get("can_resume_video"))
            self.assertEqual(snap_a.get("storyboard"), [])

            # 2. resume, edit_frame, continue_film, start_video_operation, and restart ALL refuse and never touch jobB.
            with mock.patch.object(jobs, "launch", side_effect=AssertionError("must not launch worker")):
                with self.assertRaises(InputError):
                    jobs.resume("jobA", {})
                with self.assertRaises(InputError):
                    jobs.edit_frame("jobA", "s1-1", "new prompt", {}, None)
                with self.assertRaises(InputError):
                    jobs.continue_film("jobA", {})
                with self.assertRaises(InputError):
                    jobs.start_video_operation("jobA", "assemble", {}, version="v1")
                with self.assertRaises(InputError):
                    jobs.restart(rec_a, dict(tampered_req_a), {})

            self.assertFalse((out_b / "inputs" / "assembly-edit.json").exists())
            self.assertFalse((out_b / "inputs" / "frame-edit.json").exists())
            self.assertEqual((out_b / "clips" / "seg1.mp4").read_bytes(), b"JOB_B_PAID_CLIP")

            # 3. Tampering demo=True on live kind='one' job also fails closed in _snapshot and resume().
            out_one = root / "jobs" / "oneLive"
            (out_one / "inputs").mkdir(parents=True)
            (out_one / "state.json").write_text(json.dumps({}), encoding="utf-8")
            (out_one / "inputs" / "request.json").write_text(json.dumps({
                "kind": "one", "demo": True, "output_dir": str(out_one),
                "prompt": "hello", "seconds": 5, "aspect": "9:16", "images": [],
            }), encoding="utf-8")
            rec_one = {
                "id": "oneLive", "kind": "one", "demo": False, "output_dir": str(out_one),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-one",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["oneLive"] = rec_one
            jobs.save(rec_one)
            snap_one = jobs.snapshot("oneLive", include_logs=False)
            self.assertTrue(snap_one.get("state_unreadable"))
            self.assertFalse(snap_one.get("can_resume_video"))
            with mock.patch.object(jobs, "launch", side_effect=AssertionError("must not launch demo over live job")):
                with self.assertRaises(InputError):
                    jobs.resume("oneLive", {})


class ShipPass2WorkerToctouAndServerPinningRegressionsTest(unittest.TestCase):
    """Red-first regressions for Step 9 Pass 2 Red Team CRITICAL findings."""

    # Value: protects=Jobs.run() child_env identity injection + demo API key scrubbing and worker __main__ safe_read_json/pinning in storyboard.py, segments.py, and demo.py; fails_when=demo child_env leaks provider API keys, Jobs.run omits H3_WORKBENCH_OUTPUT_DIR/KIND/DEMO, or worker __main__ executes tampered/symlinked request.json; why_new=Pass 1 only pinned parent loaders in workbench/jobs.py and never tested child_env scrubbing or worker subprocess entrypoints; seam=none; no_claim=live external API calls (invokes real worker subprocesses offline)
    def test_worker_subprocess_pins_identity_scrubs_demo_keys_and_refuses_tampered_or_symlink_request(self):
        import subprocess
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            # 1. Jobs.run() injects H3_WORKBENCH_OUTPUT_DIR/KIND/DEMO and scrubs API keys on demo=True jobs.
            demo_out = root / "jobs" / "demo-scrub"
            (demo_out / "inputs").mkdir(parents=True)
            req_demo = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                "output_dir": str(demo_out), "film": _sample_film(root, shots=1), "lang": "en",
            }
            (demo_out / "inputs" / "request.json").write_text(json.dumps(req_demo), encoding="utf-8")
            rec_demo = {
                "id": "demoScrub1", "kind": "film", "demo": True, "output_dir": str(demo_out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-demo1",
            }
            jobs.records["demoScrub1"] = rec_demo
            jobs.save(rec_demo)

            captured_env = {}

            class _FakeProc:
                pid = 999999
                stdout = io.StringIO("")
                def wait(self):
                    return 0
                def poll(self):
                    return 0

            def _fake_start(argv, **kw):
                captured_env.update(kw.get("env") or {})
                return _FakeProc()

            live_env = {
                "PATH": os.environ.get("PATH", ""),
                "RUNNINGHUB_API_KEY": "dummy-rh-val",
                "APIMART_API_KEY": "dummy-ap-val",
                "COMFYUI_API_KEY": "dummy-cf-val",
                "GEMINI_API_KEY": "dummy-gm-val",
                "CUSTOM_API_KEY": "dummy-cust-val",
            }
            with mock.patch("workbench.jobs.subprocess.Popen", side_effect=_fake_start), \
                 mock.patch("workbench.jobs.stop_posix_descendants_on_exit"), \
                 mock.patch.object(jobs, "_sync_completed_outputs_on_zero_exit", return_value="succeeded"):
                jobs.run(rec_demo, req_demo, live_env)

            self.assertEqual(captured_env.get("H3_WORKBENCH_OUTPUT_DIR"), str(demo_out))
            self.assertEqual(captured_env.get("H3_WORKBENCH_KIND"), "film")
            self.assertEqual(captured_env.get("H3_WORKBENCH_DEMO"), "1")
            for k in ("RUNNINGHUB_API_KEY", "APIMART_API_KEY", "COMFYUI_API_KEY", "GEMINI_API_KEY", "CUSTOM_API_KEY"):
                self.assertNotIn(k, captured_env)

            # 2. All three worker __main__ entrypoints refuse tampered output_dir (isolated from demo/kind),
            #    and load_worker_request independently refuses demo mismatch, kind mismatch, request_path mismatch, and ../NUL paths.
            from h3ref import control

            other_out = root / "jobs" / "victim-dir"
            (other_out / "inputs").mkdir(parents=True)
            worker_out = root / "jobs" / "worker-tamper"
            (worker_out / "inputs").mkdir(parents=True)
            tampered_path = worker_out / "inputs" / "request.json"
            sample_film = _sample_film(root, shots=1)
            base_env = {
                **os.environ,
                "H3_WORKBENCH_WORKER": "1",
                "H3_WORKBENCH_OPERATION_ID": "op-w1",
                "H3_WORKBENCH_OUTPUT_DIR": str(worker_out),
                "H3_WORKBENCH_KIND": "film",
                "H3_WORKBENCH_DEMO": "1",
            }
            # 2a. Only output_dir tampered (kind and demo match).
            tampered_path.write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "assemble",
                "output_dir": str(other_out), "film": sample_film, "lang": "en",
            }), encoding="utf-8")
            for mod in ("workbench.storyboard", "workbench.segments", "workbench.demo"):
                proc = subprocess.run(
                    [sys.executable, "-m", mod, str(tampered_path)],
                    cwd=str(ROOT), env=base_env, capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(proc.returncode, 0, f"{mod} must fail closed on tampered output_dir")
                self.assertIn("output_dir", (proc.stderr + proc.stdout).lower())

            # 2b. Only demo tampered (output_dir and kind match).
            tampered_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(worker_out), "film": sample_film, "lang": "en",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "H3_WORKBENCH_DEMO"):
                control.load_worker_request(tampered_path, env=base_env)

            # 2c. Only kind tampered (output_dir and demo match).
            tampered_path.write_text(json.dumps({
                "kind": "one", "demo": True, "frames": "shot", "operation": "pipeline",
                "output_dir": str(worker_out), "film": sample_film, "lang": "en",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "H3_WORKBENCH_KIND"):
                control.load_worker_request(tampered_path, env=base_env)

            # 2d. request_path does not match H3_WORKBENCH_OUTPUT_DIR.
            foreign_req = other_out / "inputs" / "request.json"
            foreign_req.write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                "output_dir": str(other_out), "film": sample_film, "lang": "en",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "H3_WORKBENCH_OUTPUT_DIR"):
                control.load_worker_request(foreign_req, env=base_env)

            # 2e. Path traversal '..' and NUL byte rejected.
            with self.assertRaisesRegex(ValueError, "Unsafe worker request.json path"):
                control.load_worker_request(str(worker_out / "inputs" / ".." / "inputs" / "request.json"), env=base_env)
            with self.assertRaisesRegex(ValueError, "Unsafe worker request.json path"):
                control.load_worker_request(str(tampered_path) + "\x00bad", env=base_env)

            if os.name != "nt":
                sym_dir = root / "jobs" / "worker-sym"
                (sym_dir / "inputs").mkdir(parents=True)
                ext_req = root / "external-req.json"
                ext_req.write_text(json.dumps({
                    "kind": "one", "demo": True, "output_dir": str(sym_dir),
                    "prompt": "hi", "seconds": 5, "aspect": "9:16", "images": [], "lang": "en",
                }), encoding="utf-8")
                sym_req = sym_dir / "inputs" / "request.json"
                os.symlink(ext_req, sym_req)
                sym_env = {
                    **os.environ,
                    "H3_WORKBENCH_WORKER": "1",
                    "H3_WORKBENCH_OUTPUT_DIR": str(sym_dir),
                    "H3_WORKBENCH_KIND": "one",
                    "H3_WORKBENCH_DEMO": "1",
                }
                proc_sym = subprocess.run(
                    [sys.executable, "-m", "workbench.demo", str(sym_req)],
                    cwd=str(ROOT), env=sym_env, capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(proc_sym.returncode, 0, "demo worker must refuse symlinked request.json")

    # Value: protects=workbench/jobs.py Jobs.delete() against fail-open TOCTOU when worker.lock is created concurrently between os.lstat(ENOENT) and open_safe_posix_worker_lock(create=True); fails_when=PermissionError after lock_confirmed_absent=True skips lock guard even though worker.lock now exists on disk; why_new=Pass 1 only tested pre-existing lock or chmod 000 inputs/, never concurrent worker.lock creation between lstat and open; seam=none; no_claim=kernel-level lock race beyond deterministic hook injection
    @unittest.skipIf(os.name == "nt", "POSIX worker.lock TOCTOU test")
    def test_delete_fails_closed_when_worker_lock_appears_between_lstat_and_open(self):
        import errno
        from workbench import jobs as jobs_mod
        from workbench.jobs import JobControlStateError, Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            out = root / "jobs" / "toctou-del"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text("{}", encoding="utf-8")
            rec = {
                "id": "del_toctou", "kind": "one", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-toctou",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["del_toctou"] = rec
            jobs.save(rec)

            orig_open = jobs_mod.control.open_safe_posix_worker_lock

            # Simulate another UID creating worker.lock right after os.lstat(FileNotFoundError), causing EACCES on open(create=True).
            def _race_create_and_eacces(job_dir, *, create=False):
                if not create:
                    return orig_open(job_dir, create=False)
                (Path(job_dir) / "inputs" / "worker.lock").write_bytes(b"")
                raise PermissionError(errno.EACCES, "Permission denied by concurrent owner")

            with mock.patch.object(jobs_mod.control, "open_safe_posix_worker_lock", side_effect=_race_create_and_eacces):
                with self.assertRaises(JobControlStateError) as err:
                    jobs.delete("del_toctou")
                self.assertEqual(err.exception.key, "job_delete_active")

    # Value: protects=workbench/server.py /prefill, /characters/<index>, and /frames/<key>/references/<index> against tampered output_dir/kind/demo in inputs/request.json; fails_when=/prefill returns HTTP 200 with demo=false on a demo job or reference endpoints serve local files by trusting tampered saved['demo']; why_new=Pass 1 pinned workbench/jobs.py loaders only, leaving server.py's three direct request.json readers unvalidated; seam=none; no_claim=compromise of .workbench/jobs/<id>.json itself
    def test_server_prefill_and_reference_endpoints_reject_tampered_request_identity(self):
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text("", encoding="utf-8")
            storage = root / ".workbench"
            out = root / "jobs" / "demo-film-srv"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "clips").mkdir()
            film_doc = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            # Tamper demo=False on an authoritative demo=True job record!
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc,
            }), encoding="utf-8")
            (storage / "jobs").mkdir(parents=True)
            (storage / "jobs" / "srvdemo1.json").write_text(json.dumps({
                "id": "srvdemo1", "kind": "film", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "succeeded", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-srv1",
            }), encoding="utf-8")

            app = create_app(storage, env_file)
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            h = {"X-Workbench": "1"}

            r_prefill = client.get("/api/jobs/srvdemo1/prefill", headers=h)
            self.assertEqual(r_prefill.status_code, 400, r_prefill.get_data(as_text=True))
            self.assertEqual(r_prefill.get_json()["code"], "job_prefill_corrupt")

            r_char = client.get("/api/jobs/srvdemo1/characters/0", headers=h)
            self.assertEqual(r_char.status_code, 400, r_char.get_data(as_text=True))

            r_ref = client.get("/api/jobs/srvdemo1/frames/s1-1/references/0", headers=h)
            self.assertEqual(r_ref.status_code, 400, r_ref.get_data(as_text=True))


class ShipPass3BlockingFixesRegressionsTest(unittest.TestCase):
    """Red-first regressions for Pass 3 / Step 11 blocking and FIXABLE findings (#1-#6)."""

    # Value: protects=Jobs.run() env injection/scrubbing of H3_WORKBENCH_OPERATION & H3_WORKBENCH_DRAIN_NO_ASSEMBLE, control.load_worker_request() pinning of drain_only/drain_no_assemble/operation, and storyboard/segments H3_DRAIN_ONLY=1 fallbacks; fails_when=tampered inputs/request.json escalates drain worker to paid run/assembly or switches operation from frames/assemble to pipeline/segment; why_new=Pass 2 only pinned output_dir/kind/demo and ignored drain_only/drain_no_assemble/operation; seam=none; no_claim=live cloud API calls
    def test_worker_pins_drain_only_drain_no_assemble_and_operation_and_env_fallbacks(self):
        import subprocess
        from h3ref import control, film
        from workbench import segments as seg_mod, storyboard as sb_mod
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            film_doc = _sample_film(root, shots=2)
            out = root / "jobs" / "drain-pin"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "clips").mkdir()
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": "v1", "dirty_segments": []}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")

            captured_envs = []

            class _FakeProc:
                pid = 999998
                stdout = io.StringIO("")
                def wait(self, timeout=None):
                    return 0
                def poll(self):
                    return 0

            def _capture_popen(argv, **kw):
                captured_envs.append(dict(kw.get("env") or {}))
                return _FakeProc()

            # 1a. Jobs.run() injects H3_WORKBENCH_OPERATION, H3_DRAIN_ONLY, and H3_WORKBENCH_DRAIN_NO_ASSEMBLE on drain runs.
            req_drain = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
                "drain_only": True, "drain_no_assemble": True,
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req_drain), encoding="utf-8")
            rec_drain = {
                "id": "drpin1", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-drpin1",
            }
            jobs.records["drpin1"] = rec_drain
            jobs.save(rec_drain)
            with mock.patch("workbench.jobs.subprocess.Popen", side_effect=_capture_popen), \
                 mock.patch("workbench.jobs.stop_posix_descendants_on_exit"), \
                 mock.patch.object(jobs, "_sync_completed_outputs_on_zero_exit", return_value="paused"):
                jobs.run(rec_drain, req_drain, {"PATH": os.environ.get("PATH", "")})

            self.assertEqual(captured_envs[-1].get("H3_WORKBENCH_OPERATION"), "pipeline")
            self.assertEqual(captured_envs[-1].get("H3_DRAIN_ONLY"), "1")
            self.assertEqual(captured_envs[-1].get("H3_WORKBENCH_DRAIN_NO_ASSEMBLE"), "1")

            # 1b. Jobs.run() clears stale H3_DRAIN_ONLY / H3_WORKBENCH_DRAIN_NO_ASSEMBLE and overwrites H3_WORKBENCH_OPERATION on non-drain runs.
            req_normal = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            rec_normal = {
                "id": "drpin2", "kind": "film", "demo": False, "output_dir": str(out),
                "created_at": "2026-12-02T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-drpin2",
            }
            jobs.records["drpin2"] = rec_normal
            jobs.save(rec_normal)
            stale_env = {
                "PATH": os.environ.get("PATH", ""),
                "H3_DRAIN_ONLY": "1",
                "H3_WORKBENCH_DRAIN_NO_ASSEMBLE": "1",
                "H3_WORKBENCH_OPERATION": "pipeline",
            }
            with mock.patch("workbench.jobs.subprocess.Popen", side_effect=_capture_popen), \
                 mock.patch("workbench.jobs.stop_posix_descendants_on_exit"), \
                 mock.patch.object(jobs, "_sync_completed_outputs_on_zero_exit", return_value="succeeded"):
                jobs.run(rec_normal, req_normal, stale_env)

            self.assertEqual(len(captured_envs), 2)
            self.assertEqual(captured_envs[-1].get("H3_WORKBENCH_OPERATION"), "frames")
            self.assertNotIn("H3_DRAIN_ONLY", captured_envs[-1])
            self.assertNotIn("H3_WORKBENCH_DRAIN_NO_ASSEMBLE", captured_envs[-1])

            # 2. control.load_worker_request() fails closed on tampered drain_only, drain_no_assemble, and operation.
            req_path = out / "inputs" / "request.json"
            base_worker_env = {
                "H3_WORKBENCH_OUTPUT_DIR": str(out),
                "H3_WORKBENCH_KIND": "film",
                "H3_WORKBENCH_DEMO": "0",
            }
            # 2a. H3_DRAIN_ONLY=1 refuses missing or False drain_only.
            for bad_drain in ({}, {"drain_only": False}):
                req_path.write_text(json.dumps({
                    "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                    "output_dir": str(out), "film": film_doc, "lang": "en", **bad_drain,
                }), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "H3_DRAIN_ONLY"):
                    control.load_worker_request(req_path, env={**base_worker_env, "H3_DRAIN_ONLY": "1"})

            # 2b. H3_WORKBENCH_DRAIN_NO_ASSEMBLE=1 refuses missing or False drain_no_assemble.
            for bad_na in ({}, {"drain_no_assemble": False}):
                req_path.write_text(json.dumps({
                    "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                    "output_dir": str(out), "film": film_doc, "lang": "en", "drain_only": True, **bad_na,
                }), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "H3_WORKBENCH_DRAIN_NO_ASSEMBLE"):
                    control.load_worker_request(
                        req_path,
                        env={**base_worker_env, "H3_DRAIN_ONLY": "1", "H3_WORKBENCH_DRAIN_NO_ASSEMBLE": "1"},
                    )

            # 2c. H3_WORKBENCH_OPERATION refuses tampered operation or deleted non-pipeline operation.
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "H3_WORKBENCH_OPERATION"):
                control.load_worker_request(req_path, env={**base_worker_env, "H3_WORKBENCH_OPERATION": "frames"})
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "H3_WORKBENCH_OPERATION"):
                control.load_worker_request(req_path, env={**base_worker_env, "H3_WORKBENCH_OPERATION": "assemble"})

            # 2d. Matching drain_only + drain_no_assemble + operation loads and pins cleanly.
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
                "drain_only": True, "drain_no_assemble": True,
            }), encoding="utf-8")
            loaded = control.load_worker_request(
                req_path,
                env={
                    **base_worker_env,
                    "H3_WORKBENCH_OPERATION": "pipeline",
                    "H3_DRAIN_ONLY": "1",
                    "H3_WORKBENCH_DRAIN_NO_ASSEMBLE": "1",
                },
            )
            self.assertIs(loaded["drain_only"], True)
            self.assertIs(loaded["drain_no_assemble"], True)
            self.assertEqual(loaded["operation"], "pipeline")

            # 2e. Subprocess storyboard worker refuses tampered drain_only=False under H3_DRAIN_ONLY=1.
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en", "drain_only": False,
            }), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "workbench.storyboard", str(req_path)],
                cwd=str(ROOT),
                env={
                    **os.environ,
                    **base_worker_env,
                    "H3_WORKBENCH_WORKER": "1",
                    "H3_WORKBENCH_OPERATION": "pipeline",
                    "H3_DRAIN_ONLY": "1",
                },
                capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("h3_drain_only", (proc.stderr + proc.stdout).lower())

            # 3. Direct storyboard/segments fallback respect for H3_DRAIN_ONLY=1 even when request lacks drain_only.
            # 3a. storyboard.regenerate() pauses without calling frames.draw.
            rev = "a" * 32
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "edited prompt", "revision": rev,
                "previous": {}, "task": None, "applied": False,
            }), encoding="utf-8")
            req_frame_no_flag = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "frame",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(sb_mod.frames, "draw", side_effect=AssertionError("must not draw under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    sb_mod.regenerate(req_frame_no_flag)

            # 3b. storyboard.run() skips invalidate_segments and passes drain_only=True + no_assemble=True.
            req_pipe_no_flag = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
                "redo": [1], "reset_applied": False,
            }
            seen_film_run = {}

            def _fake_film_run(out_dir, film_path, mode, run_redo, **kw):
                seen_film_run["run_redo"] = run_redo
                seen_film_run.update(kw)

            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1", "H3_WORKBENCH_DRAIN_NO_ASSEMBLE": "1"}, clear=False), \
                 mock.patch.object(film, "invalidate_segments", side_effect=AssertionError("must not invalidate under H3_DRAIN_ONLY")), \
                 mock.patch.object(film, "run", side_effect=_fake_film_run):
                sb_mod.run(req_pipe_no_flag)
            self.assertIs(seen_film_run.get("drain_only"), True)
            self.assertIs(seen_film_run.get("no_assemble"), True)
            self.assertEqual(seen_film_run.get("run_redo"), [1])

            # 3c. segments.assemble() pauses without calling media.join.
            seg1_clip = out / "clips" / "seg1.mp4"
            seg1_clip.write_bytes(b"FAKE_CLIP_BYTES")
            req_asm_no_flag = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "assemble",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            asm_ver = seg_mod.assembly_status(req_asm_no_flag)["version"]
            (out / "inputs" / "assembly-edit.json").write_text(json.dumps({
                "version": asm_ver, "revision": "b" * 32, "applied": False, "generated": False,
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(seg_mod.media, "join", side_effect=AssertionError("must not join under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    seg_mod.assemble(req_asm_no_flag)

            # 3d. segments.regenerate() pauses without calling film.gen_segment or rewrite.
            seg_rev = "c" * 32
            staged_dir = out / "inputs" / f"segment-{seg_rev}"
            staged_dir.mkdir(parents=True)
            (staged_dir / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            clip_ver = seg_mod.clip_version(seg1_clip, out)
            (out / "inputs" / "segment-edit.json").write_text(json.dumps({
                "number": 1, "revision": seg_rev, "version": clip_ver, "prompt": "new seg prompt",
                "prompt_format": "source", "previous": {}, "applied": False,
            }), encoding="utf-8")
            req_seg_no_flag = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "segment",
                "segment": 1, "segment_revision": seg_rev,
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(film.rewrite, "rewrite", side_effect=AssertionError("must not rewrite under H3_DRAIN_ONLY")), \
                 mock.patch.object(film, "gen_segment", side_effect=AssertionError("must not gen_segment under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    seg_mod.regenerate(req_seg_no_flag)

            # 3e. segments.rewrite_prompts() pauses without calling rewrite.
            (out / "inputs" / "segment-edit.json").unlink(missing_ok=True)
            rw_rev = "d" * 32
            (out / "inputs" / "prompt-rewrite.json").write_text(json.dumps({
                "revision": rw_rev, "mode": "batch", "applied": False, "completed": [],
                "targets": [{"number": 1, "prompt": "rewrite me", "expected_revision": None, "expected_h3": ""}],
            }), encoding="utf-8")
            req_rw_no_flag = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "rewrite_prompts",
                "segment_revision": rw_rev, "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(film.rewrite, "rewrite", side_effect=AssertionError("must not rewrite under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    seg_mod.rewrite_prompts(req_rw_no_flag)

    # Value: protects=h3ref/film.py _run_locked/stage_frames/stage_generate/_generate_segment and h3ref.py film CLI against H3_DRAIN_ONLY=1 being ignored when drain_only param defaults to False; fails_when=H3_DRAIN_ONLY=1 silently runs invalidate_segments() or submits new paid frames/video tasks; why_new=prior drain tests passed drain_only=True explicitly and never tested env-only H3_DRAIN_ONLY=1 in film.py or h3ref.py film; seam=none; no_claim=live cloud API calls
    def test_h3_drain_only_env_enforced_in_film_stages_generate_segment_and_cli(self):
        import importlib.util
        from PIL import Image
        from h3ref import control, film

        cli_spec = importlib.util.spec_from_file_location("h3ref_cli_drain_check", ROOT / "h3ref.py")
        cli_mod = importlib.util.module_from_spec(cli_spec)
        cli_spec.loader.exec_module(cli_mod)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=2)
            out = root / "film-drain-env"
            (out / "frames").mkdir(parents=True)
            (out / "clips").mkdir(parents=True)
            film_path = root / "film.json"
            film_path.write_text(json.dumps(script), encoding="utf-8")
            loaded_film = film.load(film_path, check_images=True)
            segs = film.plan(loaded_film["shots"])
            pics = {s["idx"]: film.refs(loaded_film, s, "shot") for s in segs}

            # 1. stage_frames() with default drain_only=False under H3_DRAIN_ONLY=1 must pause and never pay.
            job_f = film.Job(out)
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(film.frames, "describe_composition", side_effect=AssertionError("must not plan under H3_DRAIN_ONLY")), \
                 mock.patch.object(film.frames, "draw", side_effect=AssertionError("must not draw under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    film.stage_frames(job_f, loaded_film, segs, pics)

            # 2. _generate_segment() directly under H3_DRAIN_ONLY=1 with no task must pause before upload/submit.
            for p in pics[0]:
                if p["kind"] == "frame":
                    Image.new("RGB", (64, 64), "#224466").save(out / "frames" / f"s1-{p['shot'] + 1}.png")
            job_g = film.Job(out)
            job_g.put("segs", "0", h3="subject_definitions:\n<Subject 1> from <Picture 1>")
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(film.rh, "upload", side_effect=AssertionError("must not upload under H3_DRAIN_ONLY")), \
                 mock.patch.object(film.rh, "submit", side_effect=AssertionError("must not submit under H3_DRAIN_ONLY")), \
                 mock.patch.object(film.comfy, "upload_many", side_effect=AssertionError("must not upload under H3_DRAIN_ONLY")), \
                 mock.patch.object(film.comfy, "submit_with_retry", side_effect=AssertionError("must not submit under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    film._generate_segment(job_g, loaded_film, segs[0], pics[0])

            # 3. stage_generate() with default drain_only=False under H3_DRAIN_ONLY=1 must pause and never submit.
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(film, "gen_segment", side_effect=AssertionError("must not submit unsubmitted seg under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    film.stage_generate(job_g, loaded_film, segs, pics, "shot")

            # 4. film.run(..., redo=[1]) with default drain_only=False under H3_DRAIN_ONLY=1 must NOT invalidate_segments()
            #    and must pause without calling stage_prompts or assembling.
            seg1_clip = out / "clips" / "seg1.mp4"
            seg1_clip.write_bytes(b"PAID_CLIP_KEEP")
            job_r = film.Job(out)
            job_r.put("segs", "0", task="paid-task-1", file=str(seg1_clip), cny=1.25)
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(film, "invalidate_segments", side_effect=AssertionError("must not invalidate under H3_DRAIN_ONLY")), \
                 mock.patch.object(film, "stage_prompts", side_effect=AssertionError("must not rewrite prompts under H3_DRAIN_ONLY")), \
                 mock.patch.object(film.media, "join", side_effect=AssertionError("must not assemble under H3_DRAIN_ONLY")):
                with self.assertRaises(control.JobPaused):
                    film.run(out, film_path, "shot", redo=[1])
            saved_st = json.loads((out / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_st["segs"]["0"]["task"], "paid-task-1")
            self.assertEqual(saved_st["segs"]["0"]["cny"], 1.25)

            # 5. h3ref.py film CLI forwards drain_only=True when H3_DRAIN_ONLY=1.
            seen_cli = {}

            def _fake_cli_film_run(*args, **kwargs):
                seen_cli["args"] = args
                seen_cli["kwargs"] = kwargs
                raise control.JobPaused(control_path=out / "inputs" / "control.json")

            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}, clear=False), \
                 mock.patch.object(sys, "argv", ["h3ref.py", "film", str(out), "--film", str(film_path)]), \
                 mock.patch.object(cli_mod.film, "run", side_effect=_fake_cli_film_run):
                with self.assertRaises(SystemExit) as exit_ctx:
                    cli_mod.main()
            self.assertEqual(exit_ctx.exception.code, control.EXIT_CODE_PAUSED)
            self.assertIs(seen_cli["kwargs"].get("drain_only"), True)

    # Value: protects=workbench/jobs.py _validate_and_pin_request() operation validation + kind=='one' guards at resume() and workbench/server.py in-lock record copy on reference endpoints; fails_when=tampered operation on kind=='one' bypasses validate() or 500s on review=None, tampered operation on kind=='film' mutates record['operation'] or flips can_continue, or server.py reads live mutating record outside jobs.lock; why_new=Pass 1/2 only pinned output_dir/kind/demo and left operation unpinned and server.py reference endpoints copying live record refs; seam=none; no_claim=compromise of .workbench/jobs/<id>.json itself
    def test_server_validate_and_pin_operation_kind_one_guards_and_record_copy(self):
        from PIL import Image
        from workbench import jobs as jobs_mod
        from workbench.i18n import InputError
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text("", encoding="utf-8")
            storage = root / ".workbench"
            app = create_app(storage, env_file)
            jobs = app.extensions["jobs"]
            self.addCleanup(jobs.close)
            client = app.test_client()
            h = {"X-Workbench": "1"}

            # 1. kind='one' with tampered operation='frame' or 'assemble': must fail closed (400, never 200 or 500 TypeError).
            for bad_op in ("frame", "assemble", "segment", "rewrite_prompts"):
                out_one = root / "jobs" / f"one-{bad_op}"
                (out_one / "inputs").mkdir(parents=True)
                (out_one / "state.json").write_text("{}", encoding="utf-8")
                (out_one / "inputs" / "request.json").write_text(json.dumps({
                    "kind": "one", "demo": False, "operation": bad_op, "output_dir": str(out_one),
                    "prompt": "hello", "seconds": 5, "aspect": "9:16", "images": [],
                }), encoding="utf-8")
                jid = f"one_{bad_op}"
                rec_one = {
                    "id": jid, "kind": "one", "demo": False, "output_dir": str(out_one),
                    "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                    "lang": "en", "operation": "pipeline", "operation_id": f"op-{jid}",
                    "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
                }
                jobs.records[jid] = rec_one
                jobs.save(rec_one)

                snap = jobs.snapshot(jid, include_logs=False)
                self.assertTrue(snap["state_unreadable"], f"kind=one operation={bad_op} must be unreadable")
                self.assertFalse(snap["can_resume_video"])
                with mock.patch.object(jobs, "launch", side_effect=AssertionError("must not launch tampered kind=one")):
                    resp = client.post(f"/api/jobs/{jid}/resume", json={}, headers=h)
                self.assertEqual(resp.status_code, 400, f"kind=one operation={bad_op}: {resp.get_data(as_text=True)}")
                self.assertEqual(jobs.records[jid]["operation"], "pipeline")
                with self.assertRaises(InputError):
                    jobs.restart(rec_one, {"kind": "one", "demo": False, "operation": bad_op, "output_dir": str(out_one)}, {})

            # 2. kind='film' with tampered operation mismatches record['operation'] -> fails closed in _snapshot, resume, and refs,
            #    while /prefill allows valid film ops (check_operation=False) and rejects unknown ops.
            film_doc = _sample_film(root, shots=2)
            out_f = root / "jobs" / "film-op-tamper"
            (out_f / "inputs").mkdir(parents=True)
            (out_f / "frames").mkdir()
            (out_f / "clips").mkdir()
            for key in ("s1-1", "s1-2"):
                Image.new("RGB", (64, 64), "#224466").save(out_f / "frames" / f"{key}.png")
            (out_f / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_f / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": None, "dirty_segments": []}), encoding="utf-8")
            (out_f / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            # Tamper request.json from frames -> pipeline while record['operation']=='frames'.
            (out_f / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out_f), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            rec_f = {
                "id": "filmop1", "kind": "film", "demo": False, "output_dir": str(out_f),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": None,
                "lang": "en", "operation": "frames", "operation_id": "op-filmop1",
                "has_unsettled_tasks": False, "state_unreadable": False, "state_seeded": True,
            }
            jobs.records["filmop1"] = rec_f
            jobs.save(rec_f)

            snap_f = jobs.snapshot("filmop1", include_logs=False)
            self.assertTrue(snap_f["state_unreadable"])
            self.assertFalse(snap_f["can_continue"])
            self.assertFalse(snap_f["can_resume_video"])
            with mock.patch.object(jobs, "launch", side_effect=AssertionError("must not launch mismatched op")):
                r_res = client.post("/api/jobs/filmop1/resume", json={}, headers=h)
            self.assertEqual(r_res.status_code, 400, r_res.get_data(as_text=True))
            self.assertEqual(jobs.records["filmop1"]["operation"], "frames")
            self.assertEqual(client.get("/api/jobs/filmop1/characters/0", headers=h).status_code, 400)
            self.assertEqual(client.get("/api/jobs/filmop1/frames/s1-1/references/0", headers=h).status_code, 400)
            # /prefill uses check_operation=False so valid film operation still prefills, while bogus operation fails 400.
            self.assertEqual(client.get("/api/jobs/filmop1/prefill", headers=h).status_code, 200)
            (out_f / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "bogus_op",
                "output_dir": str(out_f), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            self.assertEqual(client.get("/api/jobs/filmop1/prefill", headers=h).status_code, 400)

            # 3. Compatible state: record['operation']=='frame' with drain_only=True + _restore_operation='frame'
            #    is accepted and pinned back to 'frame' (cannot escalate to 'pipeline').
            rec_restore = dict(rec_f, operation="frame")
            pinned_rst, bad_rst = jobs_mod._validate_and_pin_request({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out_f), "film": film_doc, "lang": "en",
            }, rec_restore)
            self.assertFalse(bad_rst)
            self.assertIsNotNone(pinned_rst)
            self.assertEqual(pinned_rst["operation"], "frame")

            # 4. server.py /characters/<index> and /frames/<key>/references/<index> must pass a dict copy of record,
            #    not the live self.records[id] object, to _validate_and_pin_request outside jobs.lock.
            (out_f / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "frames",
                "output_dir": str(out_f), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            orig_validate = jobs_mod._validate_and_pin_request
            seen_is_live = []

            def _spy_validate(req, rec, **kw):
                seen_is_live.append(rec is jobs.records["filmop1"])
                return orig_validate(req, rec, **kw)

            with mock.patch.object(jobs_mod, "_validate_and_pin_request", side_effect=_spy_validate):
                r_c = client.get("/api/jobs/filmop1/characters/0", headers=h)
                r_r = client.get("/api/jobs/filmop1/frames/s1-1/references/0", headers=h)
            try:
                self.assertEqual(r_c.status_code, 200)
                self.assertEqual(r_r.status_code, 200)
            finally:
                r_c.close()
                r_r.close()
            self.assertEqual(seen_is_live, [False, False], "server.py must copy record inside jobs.lock")

    # Value: protects=Jobs.snapshot()/_snapshot() passing _held_lock_dir into _record_owns_live_process() so holding worker.lock during continue_film/edit_frame/start_video_operation/resume does not self-deadlock convergence of interrupted+stop_requested jobs; fails_when=POSIX self-flock causes BlockingIOError inside _snapshot(), refusing to settle interrupted+stop_requested to stopped and returning HTTP 400 on /continue; why_new=prior interrupted+stop_requested tests mocked _record_owns_live_process or called snapshot() before holding worker.lock; seam=none; no_claim=Windows (POSIX flock self-lock semantics)
    @unittest.skipIf(os.name == "nt", "POSIX flock self-lock test")
    def test_posix_self_lock_does_not_block_interrupted_stop_requested_continue_and_ops(self):
        from PIL import Image
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            film_doc = _sample_film(root, shots=2)

            def _seed_interrupted_stop_film(jid: str, *, operation: str = "frames", confirmed: bool = False):
                out = root / "jobs" / jid
                (out / "inputs").mkdir(parents=True)
                (out / "frames").mkdir()
                (out / "clips").mkdir()
                for key in ("s1-1", "s1-2"):
                    Image.new("RGB", (64, 64), "#224466").save(out / "frames" / f"{key}.png")
                (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
                (out / "inputs" / "demo-film.json").write_text(json.dumps(film_doc), encoding="utf-8")
                (out / "inputs" / "worker.lock").write_bytes(b"")
                req = {
                    "kind": "film", "demo": True, "frames": "shot", "operation": operation,
                    "output_dir": str(out), "film": film_doc, "lang": "en",
                }
                (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
                (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                if confirmed:
                    (out / "clips" / "seg1.mp4").write_bytes(b"DEMO_SEG1")
                rec = {
                    "id": jid, "kind": "film", "demo": True, "output_dir": str(out),
                    "created_at": "2026-12-02T00:00:00+0000", "status": "interrupted", "error": "interrupted",
                    "lang": "en", "operation": operation, "operation_id": f"op-{jid}",
                    "stop_requested": True,
                }
                jobs.records[jid] = rec
                jobs.save(rec)
                # Compute review version without converging status by reading review_status directly.
                from workbench.storyboard import review_status, view
                sb = view(req, [], True, jid)
                rev_ver = review_status(req, sb)["version"]
                (out / "inputs" / "review.json").write_text(
                    json.dumps({"confirmed_version": rev_ver if confirmed else None, "dirty_segments": []}),
                    encoding="utf-8",
                )
                return out, rev_ver

            # 1. continue_film() on interrupted+stop_requested must converge to stopped and succeed (not HTTP 400).
            _, rev_ver = _seed_interrupted_stop_film("cont_selflock", operation="frames", confirmed=False)
            with mock.patch.object(jobs, "launch") as m_launch:
                res = jobs.continue_film("cont_selflock", {}, confirmation={"approved": True, "review_version": rev_ver})
            self.assertEqual(res["status"], "queued")
            self.assertEqual(jobs.records["cont_selflock"]["operation"], "pipeline")
            self.assertEqual(m_launch.call_count, 1)
            jobs.records["cont_selflock"]["status"] = "succeeded"

            # 2. edit_frame() on interrupted+stop_requested with frames ready converges cleanly.
            _seed_interrupted_stop_film("ef_selflock", operation="pipeline", confirmed=True)
            with mock.patch.object(jobs, "launch") as m_launch_ef:
                res_ef = jobs.edit_frame("ef_selflock", "s1-1", "updated prompt", {}, None)
            self.assertEqual(res_ef["status"], "queued")
            self.assertEqual(jobs.records["ef_selflock"]["operation"], "frame")
            self.assertEqual(m_launch_ef.call_count, 1)
            jobs.records["ef_selflock"]["status"] = "succeeded"

            # 3. start_video_operation('assemble') on interrupted+stop_requested converges cleanly.
            out_vo, _ = _seed_interrupted_stop_film("vo_selflock", operation="pipeline", confirmed=True)
            from workbench import segments as seg_mod
            asm_ver = seg_mod.assembly_status({
                "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out_vo), "film": film_doc, "lang": "en",
            })["version"]
            with mock.patch.object(jobs, "launch") as m_launch_vo:
                res_vo = jobs.start_video_operation("vo_selflock", "assemble", {}, version=asm_ver)
            self.assertEqual(res_vo["status"], "queued")
            self.assertEqual(jobs.records["vo_selflock"]["operation"], "assemble")
            self.assertEqual(m_launch_vo.call_count, 1)
            jobs.records["vo_selflock"]["status"] = "succeeded"

            # 4. resume() on interrupted+stop_requested converges stop_requested before relaunch.
            _seed_interrupted_stop_film("res_selflock", operation="frames", confirmed=False)
            with mock.patch.object(jobs, "launch") as m_launch_res:
                res_r = jobs.resume("res_selflock", {})
            self.assertEqual(res_r["status"], "queued")
            self.assertNotIn("stop_requested", jobs.records["res_selflock"])
            self.assertEqual(m_launch_res.call_count, 1)

    # Value: protects=Jobs.create() and Jobs.restart() against leaking phantom in-memory status='queued' records when self.save(record) raises OSError; fails_when=self.save() OSError leaves self.records stuck in 'queued' with no worker thread, wedging available()/delete()/stop() permanently; why_new=prior tests never failed self.save() during create() or restart(); seam=none; no_claim=filesystem-level durability beyond atomic write_json
    def test_create_and_restart_rollback_in_memory_queued_state_on_save_failure(self):
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            # 1. Jobs.create() failure in self.save() must leave self.records empty and jobs.available() unblocked.
            payload = {
                "kind": "one", "demo": True, "prompt": "hello", "seconds": 5,
                "aspect": "9:16", "images": [], "output_dir": str(root / "jobs" / "create-fail"),
            }
            with mock.patch.object(jobs, "save", side_effect=OSError("read-only storage")), \
                 mock.patch.object(jobs, "launch", side_effect=AssertionError("must not launch when save fails")):
                with self.assertRaises(OSError):
                    jobs.create(payload, {}, lang="en")
            self.assertEqual(jobs.records, {})
            jobs.available()  # Must not raise busy!

            # 2. Jobs.restart() failure in self.save() must keep original settled record intact in memory.
            out_r = root / "jobs" / "restart-fail"
            (out_r / "inputs").mkdir(parents=True)
            (out_r / "state.json").write_text("{}", encoding="utf-8")
            req_r = {
                "kind": "one", "demo": True, "operation": "pipeline",
                "output_dir": str(out_r), "prompt": "hi", "seconds": 5, "aspect": "9:16", "images": [], "lang": "en",
            }
            (out_r / "inputs" / "request.json").write_text(json.dumps(req_r), encoding="utf-8")
            orig_rec = {
                "id": "rstfail1", "kind": "one", "demo": True, "output_dir": str(out_r),
                "created_at": "2026-12-02T00:00:00+0000", "status": "paused", "error": "prev err",
                "lang": "en", "operation": "pipeline", "operation_id": "op-orig",
                "has_unsettled_tasks": True, "state_unreadable": False, "cleanup_failed": True,
                "stop_requested": True,
            }
            jobs.records["rstfail1"] = dict(orig_rec)
            jobs.save(jobs.records["rstfail1"])

            with mock.patch.object(jobs, "save", side_effect=OSError("disk full")), \
                 mock.patch.object(jobs, "launch", side_effect=AssertionError("must not launch when save fails")):
                with self.assertRaises(OSError):
                    jobs.restart(jobs.records["rstfail1"], dict(req_r), {})

            self.assertEqual(jobs.records["rstfail1"], orig_rec)
            # Must not wedge available() or delete(force=True, acknowledge_unsettled=True) once cleanup_failed is cleared.
            jobs.records["rstfail1"].pop("cleanup_failed", None)
            jobs.records["rstfail1"].pop("stop_requested", None)
            jobs.available()
            deleted = jobs.delete("rstfail1", force=True, acknowledge_unsettled=True)
            self.assertTrue(deleted["deleted"])

    # Value: protects=Jobs._persist_settled_summary_fields() failing closed with state_unreadable=True on unexpected exception; fails_when=except Exception: pass leaves stale state_unreadable=False after cleanup_failed is cleared; why_new=prior tests never raised an exception inside _compute_disk_summary during _persist_settled_summary_fields; seam=none; no_claim=none
    def test_persist_settled_summary_fields_fails_closed_on_exception(self):
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            jobs = Jobs(root, storage)
            self.addCleanup(jobs.close)

            rec = {
                "id": "sumfail1", "kind": "film", "demo": False, "output_dir": str(root / "jobs" / "sumfail1"),
                "status": "stopped", "operation": "pipeline", "state_unreadable": False, "has_unsettled_tasks": False,
            }
            with mock.patch.object(jobs, "_compute_disk_summary", side_effect=RuntimeError("disk summary boom")):
                jobs._persist_settled_summary_fields(rec, require_state_file=True)
            self.assertTrue(rec["state_unreadable"])


class ShipStep7WorkerEntrypointContractTest(unittest.TestCase):
    # Value: protects=workbench/segments.py and workbench/storyboard.py __main__ exit-75 JOB_PAUSED stderr-only boundary, segments.py unsupported-operation SystemExit guard, and h3ref/control.py load_worker_request H3_WORKBENCH_OPERATION validation (invalid op, kind=one non-pipeline, legacy omitted operation); fails_when=paused segments/storyboard workers exit 1 instead of 75 or leak JOB_PAUSED to stdout, segments __main__ crashes with raw KeyError on unsupported operation, or load_worker_request accepts invalid/kind-one non-pipeline ops or rejects legacy pipeline request.json missing operation; why_new=test_worker_cli_entrypoints_exit_75_and_emit_job_paused_to_stderr_only only invokes h3ref.py and workbench.demo, and test_worker_pins_drain_only_drain_no_assemble_and_operation_and_env_fallbacks never tests segments.py handler-is-None, segments/storyboard exit-75 subprocesses, or load_worker_request invalid/kind-one/legacy-omitted H3_WORKBENCH_OPERATION branches; seam=none; no_claim=live cloud provider network calls
    def test_segments_and_storyboard_main_exit_75_unsupported_op_and_load_worker_request_op_edges(self):
        from h3ref import control
        from workbench import segments as seg_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=1)
            out = root / "jobs" / "worker-main-edges"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir()
            (out / "clips").mkdir()
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            req_path = out / "inputs" / "request.json"

            # 1. workbench.segments __main__ rejects unsupported operation with clean SystemExit (never KeyError traceback).
            req_path.write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            env_unsup = {
                **os.environ,
                "H3_WORKBENCH_WORKER": "1",
                "H3_WORKBENCH_OPERATION_ID": "op-unsup-1",
                "H3_WORKBENCH_OUTPUT_DIR": str(out),
                "H3_WORKBENCH_KIND": "film",
                "H3_WORKBENCH_DEMO": "1",
                "H3_WORKBENCH_OPERATION": "frames",
            }
            proc_unsup = subprocess.run(
                [sys.executable, "-m", "workbench.segments", str(req_path)],
                cwd=str(ROOT), env=env_unsup, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(proc_unsup.returncode, 0)
            self.assertNotEqual(proc_unsup.returncode, control.EXIT_CODE_PAUSED)
            self.assertIn("Unsupported segments worker operation: frames", proc_unsup.stderr)
            self.assertNotIn("KeyError", proc_unsup.stderr + proc_unsup.stdout)

            # 2. workbench.segments __main__ exits 75 and writes JOB_PAUSED strictly to stderr under drain_only assemble.
            (out / "clips" / "seg1.mp4").write_bytes(b"FAKE_CLIP_BYTES")
            req_asm = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "assemble",
                "drain_only": True, "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            req_path.write_text(json.dumps(req_asm), encoding="utf-8")
            asm_ver = seg_mod.assembly_status(req_asm)["version"]
            (out / "inputs" / "assembly-edit.json").write_text(json.dumps({
                "version": asm_ver, "revision": "b" * 32, "applied": False, "generated": False,
            }), encoding="utf-8")
            env_seg75 = {
                **os.environ,
                "H3_WORKBENCH_WORKER": "1",
                "H3_WORKBENCH_OPERATION_ID": "op-seg-75",
                "H3_WORKBENCH_OUTPUT_DIR": str(out),
                "H3_WORKBENCH_KIND": "film",
                "H3_WORKBENCH_DEMO": "0",
                "H3_WORKBENCH_OPERATION": "assemble",
                "H3_DRAIN_ONLY": "1",
            }
            proc_seg75 = subprocess.run(
                [sys.executable, "-m", "workbench.segments", str(req_path)],
                cwd=str(ROOT), env=env_seg75, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc_seg75.returncode, control.EXIT_CODE_PAUSED, (proc_seg75.stdout, proc_seg75.stderr))
            self.assertNotIn("JOB_PAUSED", proc_seg75.stdout)
            self.assertIn("JOB_PAUSED", proc_seg75.stderr)
            self.assertIn("operation_id=op-seg-75", proc_seg75.stderr)

            # 3. workbench.storyboard __main__ exits 75 and writes JOB_PAUSED strictly to stderr under drain_only frame.
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "edited prompt", "revision": "a" * 32,
                "previous": {}, "task": None, "applied": False,
            }), encoding="utf-8")
            req_frame = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "frame",
                "drain_only": True, "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            req_path.write_text(json.dumps(req_frame), encoding="utf-8")
            env_sb75 = {
                **os.environ,
                "H3_WORKBENCH_WORKER": "1",
                "H3_WORKBENCH_OPERATION_ID": "op-sb-75",
                "H3_WORKBENCH_OUTPUT_DIR": str(out),
                "H3_WORKBENCH_KIND": "film",
                "H3_WORKBENCH_DEMO": "0",
                "H3_WORKBENCH_OPERATION": "frame",
                "H3_DRAIN_ONLY": "1",
            }
            proc_sb75 = subprocess.run(
                [sys.executable, "-m", "workbench.storyboard", str(req_path)],
                cwd=str(ROOT), env=env_sb75, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc_sb75.returncode, control.EXIT_CODE_PAUSED, (proc_sb75.stdout, proc_sb75.stderr))
            self.assertNotIn("JOB_PAUSED", proc_sb75.stdout)
            self.assertIn("JOB_PAUSED", proc_sb75.stderr)
            self.assertIn("operation_id=op-sb-75", proc_sb75.stderr)

            # 4. control.load_worker_request() rejects invalid H3_WORKBENCH_OPERATION, rejects kind=one non-pipeline op,
            #    and pins legacy request.json omitting 'operation' to 'pipeline' when H3_WORKBENCH_OPERATION='pipeline'.
            base_env = {
                "H3_WORKBENCH_OUTPUT_DIR": str(out),
                "H3_WORKBENCH_KIND": "film",
                "H3_WORKBENCH_DEMO": "0",
            }
            with self.assertRaisesRegex(ValueError, "Invalid H3_WORKBENCH_OPERATION"):
                control.load_worker_request(req_path, env={**base_env, "H3_WORKBENCH_OPERATION": "bogus_op"})

            req_path.write_text(json.dumps({
                "kind": "one", "demo": False, "output_dir": str(out),
                "prompt": "hello", "seconds": 5, "aspect": "9:16", "images": [], "lang": "en",
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must be pipeline for kind=one"):
                control.load_worker_request(
                    req_path,
                    env={
                        "H3_WORKBENCH_OUTPUT_DIR": str(out),
                        "H3_WORKBENCH_KIND": "one",
                        "H3_WORKBENCH_DEMO": "0",
                        "H3_WORKBENCH_OPERATION": "frames",
                    },
                )
            loaded_legacy = control.load_worker_request(
                req_path,
                env={
                    "H3_WORKBENCH_OUTPUT_DIR": str(out),
                    "H3_WORKBENCH_KIND": "one",
                    "H3_WORKBENCH_DEMO": "0",
                    "H3_WORKBENCH_OPERATION": "pipeline",
                },
            )
            self.assertEqual(loaded_legacy["operation"], "pipeline")


class ShipPass1RedTeamFixesRegressionsTest(unittest.TestCase):
    def test_restart_save_failure_rolls_back_request_json_and_keeps_job_readable(self):
        """red-team#1: Jobs.restart() rolls back inputs/request.json when self.save(candidate) raises OSError."""
        from unittest.mock import patch
        from workbench.jobs import Jobs
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            out = root / "jobs" / "restart-rollback"
            (out / "inputs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            orig_req = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(orig_req), encoding="utf-8")
            (storage / "jobs").mkdir(parents=True)
            rec = {
                "id": "restart-rollback", "kind": "film", "status": "paused",
                "output_dir": str(out), "demo": True, "operation": "frames",
                "state_seeded": True, "lang": "en",
            }
            (storage / "jobs" / "restart-rollback.json").write_text(json.dumps(rec), encoding="utf-8")

            jobs = Jobs(ROOT, storage)
            try:
                new_req = {**orig_req, "operation": "pipeline"}
                with patch.object(jobs, "save", side_effect=OSError("disk full")), patch.object(jobs, "launch"):
                    with self.assertRaises(OSError):
                        jobs.restart(jobs.find("restart-rollback"), new_req, {})
                disk_req = json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))
                self.assertEqual(disk_req["operation"], "frames")
                snap = jobs.snapshot("restart-rollback", include_logs=False)
                self.assertFalse(snap.get("state_unreadable"))
                deleted = jobs.delete("restart-rollback")
                self.assertTrue(deleted["deleted"])
            finally:
                jobs.close()

    def test_drain_restore_and_frame_failure_downgrade_persist_record_first_and_survive_oserror(self):
        """red-team#2: _restore_drain_operation_if_needed, _sync_completed_outputs_on_zero_exit, and prepare_downgrade persist record first."""
        from unittest.mock import patch
        import scripts.prepare_downgrade as pd
        from workbench import jobs as jobs_mod
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=1)

            # 1. _restore_drain_operation_if_needed when self.save raises OSError -> neither file diverges.
            storage1 = root / "wb1"
            (storage1 / "jobs").mkdir(parents=True)
            out1 = root / "jobs" / "drain-save-err"
            (out1 / "inputs").mkdir(parents=True)
            (out1 / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out1 / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out1 / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            drain_req = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out1), "film": film_doc, "lang": "en",
            }
            (out1 / "inputs" / "request.json").write_text(json.dumps(drain_req), encoding="utf-8")
            (storage1 / "jobs" / "j1.json").write_text(json.dumps({
                "id": "j1", "kind": "film", "status": "paused", "output_dir": str(out1),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            jobs1 = Jobs(ROOT, storage1)
            try:
                with patch.object(jobs1, "save", side_effect=OSError("ro fs")):
                    jobs1._finalize_run_locked(
                        "j1", jobs1.find("j1"), dict(drain_req), jobs_mod.RunState("op-drain-1"), None, False
                    )
                disk_req1 = json.loads((out1 / "inputs" / "request.json").read_text(encoding="utf-8"))
                self.assertEqual(disk_req1["operation"], "pipeline")
                self.assertEqual(disk_req1.get("_restore_operation"), "frame")
                self.assertEqual(jobs1.find("j1")["operation"], "pipeline")
                self.assertFalse(jobs1.snapshot("j1", include_logs=False).get("state_unreadable"))
            finally:
                jobs1.close()

            # 2. _restore_drain_operation_if_needed when request.json write fails AFTER record save -> valid restore_drain_match on reload.
            real_write_json = jobs_mod.write_json
            jobs1b = Jobs(ROOT, storage1)
            try:
                def fail_req_write(path, value):
                    if Path(path).name == "request.json":
                        raise OSError("req write failed")
                    return real_write_json(path, value)

                with patch.object(jobs_mod, "write_json", side_effect=fail_req_write):
                    jobs1b._finalize_run_locked(
                        "j1", jobs1b.find("j1"), dict(drain_req), jobs_mod.RunState("op-drain-2"), None, False
                    )
                disk_rec1b = json.loads((storage1 / "jobs" / "j1.json").read_text(encoding="utf-8"))
                self.assertEqual(disk_rec1b["operation"], "frame")
            finally:
                jobs1b.close()
            jobs1c = Jobs(ROOT, storage1)
            try:
                self.assertFalse(jobs1c.snapshot("j1", include_logs=False).get("state_unreadable"))
            finally:
                jobs1c.close()

            # 3. _sync_completed_outputs_on_zero_exit (pipeline -> frames on frame_failures) survives save OSError & request write OSError.
            storage2 = root / "wb2"
            (storage2 / "jobs").mkdir(parents=True)
            out2 = root / "jobs" / "ff-downgrade"
            (out2 / "inputs").mkdir(parents=True)
            (out2 / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out2 / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out2 / "state.json").write_text(json.dumps({"frames": {}, "segs": {}, "frame_failures": ["s1-1"]}), encoding="utf-8")
            pipe_req = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out2), "film": film_doc, "lang": "en",
            }
            (out2 / "inputs" / "request.json").write_text(json.dumps(pipe_req), encoding="utf-8")
            (storage2 / "jobs" / "j2.json").write_text(json.dumps({
                "id": "j2", "kind": "film", "status": "failed", "output_dir": str(out2),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            jobs2 = Jobs(ROOT, storage2)
            try:
                # Case A: self.save fails -> request.json stays 'pipeline', job remains readable.
                with patch.object(jobs2, "save", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        jobs2._sync_completed_outputs_on_zero_exit(dict(pipe_req), jobs2.find("j2"), "en", best_effort=False)
                self.assertEqual(json.loads((out2 / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "pipeline")
                self.assertFalse(jobs2.snapshot("j2", include_logs=False).get("state_unreadable"))

                # Case B: request.json write fails after self.save(candidate) -> record rolls back to 'pipeline'.
                def fail_req_only(path, value):
                    if Path(path).name == "request.json":
                        raise OSError("req write failed")
                    return real_write_json(path, value)

                with patch.object(jobs_mod, "write_json", side_effect=fail_req_only):
                    with self.assertRaises(OSError):
                        jobs2._sync_completed_outputs_on_zero_exit(dict(pipe_req), jobs2.find("j2"), "en", best_effort=False)
                self.assertEqual(json.loads((storage2 / "jobs" / "j2.json").read_text(encoding="utf-8"))["operation"], "pipeline")
                self.assertEqual(json.loads((out2 / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "pipeline")
                self.assertFalse(jobs2.snapshot("j2", include_logs=False).get("state_unreadable"))

                # Case C: both succeed -> disk record ALREADY has 'frames' even if finalize save fails later.
                res_status = jobs2._sync_completed_outputs_on_zero_exit(dict(pipe_req), jobs2.find("j2"), "en", best_effort=False)
                self.assertEqual(res_status, "succeeded")
                self.assertEqual(json.loads((storage2 / "jobs" / "j2.json").read_text(encoding="utf-8"))["operation"], "frames")
                self.assertEqual(json.loads((out2 / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "frames")
            finally:
                jobs2.close()

            # 4. scripts/prepare_downgrade.py writes job record BEFORE request.json.
            storage3 = root / "wb3"
            (storage3 / "jobs").mkdir(parents=True)
            out3 = root / "jobs" / "pd-order"
            (out3 / "inputs").mkdir(parents=True)
            (out3 / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out3 / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out3 / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            pd_req = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out3), "film": film_doc, "lang": "en",
            }
            (out3 / "inputs" / "request.json").write_text(json.dumps(pd_req), encoding="utf-8")
            (storage3 / "jobs" / "j3.json").write_text(json.dumps({
                "id": "j3", "kind": "film", "status": "paused", "output_dir": str(out3),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            write_order = []
            orig_pd_write = pd.write_json

            def record_order(path, value):
                write_order.append(Path(path).name)
                return orig_pd_write(path, value)

            with patch.object(pd, "write_json", side_effect=record_order):
                count, ids, blockers = pd.prepare_downgrade(storage3, dry_run=False)
            self.assertEqual((count, ids, blockers), (1, ["j3"], []))
            self.assertEqual(write_order, ["j3.json", "request.json"])

    def test_log_alert_tracker_anchors_job_paused_prefix(self):
        """red-team#3: real error/warning lines mentioning JOB_PAUSED are not silenced as info."""
        from h3ref.control import LogAlertTracker

        tracker = LogAlertTracker()
        self.assertEqual(tracker.feed_line("JOB_PAUSED: Paused before dispatching new paid work"), "info")
        self.assertEqual(tracker.counts, {"warn": 0, "error": 0})
        self.assertEqual(tracker.feed_line("ERROR: /tmp/JOB_PAUSED/clip.mp4 missing"), "error")
        self.assertEqual(tracker.feed_line("[WARN] path contains JOB_PAUSED marker"), "warn")
        self.assertEqual(tracker.counts, {"warn": 1, "error": 1})


class ShipPass2ReviewFixesRegressionsTest(unittest.TestCase):
    def test_restart_rejects_symlinked_output_dir_review_and_state_and_unlinks_new_request_on_save_error(self):
        """Pass 2 security#1 + testing#2: Jobs.restart() fails closed on symlinked output_dir/review.json/state.json and unlinks newly created request.json on save error."""
        from unittest.mock import patch
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)

            # 1. Symlinked output_dir pointing to external dir with regular inputs/ -> must raise OSError without modifying external files.
            victim = root / "victim"
            (victim / "inputs").mkdir(parents=True)
            (victim / "inputs" / "request.json").write_text(json.dumps({"secret": "untouched"}), encoding="utf-8")
            (victim / "inputs" / "review.json").write_text(json.dumps({"secret_review": True}), encoding="utf-8")
            out_link = root / "out_link"
            os.symlink(victim, out_link)
            (storage / "jobs" / "sym-restart.json").write_text(json.dumps({
                "id": "sym-restart", "kind": "film", "status": "paused",
                "output_dir": str(out_link), "demo": True, "operation": "frames",
                "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            jobs = Jobs(ROOT, storage)
            try:
                req = {
                    "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                    "output_dir": str(out_link), "film": film_doc, "lang": "en",
                }
                with patch.object(jobs, "launch"):
                    with self.assertRaises(OSError):
                        jobs.restart(jobs.find("sym-restart"), req, {})
                self.assertEqual(
                    json.loads((victim / "inputs" / "request.json").read_text(encoding="utf-8")),
                    {"secret": "untouched"},
                )
                self.assertEqual(
                    json.loads((victim / "inputs" / "review.json").read_text(encoding="utf-8")),
                    {"secret_review": True},
                )
            finally:
                jobs.close()

            # 2. Missing prior request.json + self.save(candidate) OSError -> newly written request.json is unlinked on rollback.
            out_new = root / "jobs" / "no-prior-req"
            (out_new / "inputs").mkdir(parents=True)
            (out_new / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (storage / "jobs" / "no-prior-req.json").write_text(json.dumps({
                "id": "no-prior-req", "kind": "film", "status": "paused",
                "output_dir": str(out_new), "demo": True, "operation": "frames",
                "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            jobs2 = Jobs(ROOT, storage)
            try:
                req2 = {
                    "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                    "output_dir": str(out_new), "film": film_doc, "lang": "en",
                }
                with patch.object(jobs2, "save", side_effect=OSError("disk full")), patch.object(jobs2, "launch"):
                    with self.assertRaises(OSError):
                        jobs2.restart(jobs2.find("no-prior-req"), req2, {})
                self.assertFalse((out_new / "inputs" / "request.json").exists())
            finally:
                jobs2.close()

    def test_prepare_downgrade_retry_heals_interrupted_and_failed_split_restore_operation(self):
        """Pass 2 red-team#1: prepare_downgrade retry finishes request.json restoration after first write failure and heals settled records with leftover _restore_operation."""
        from unittest.mock import patch
        import scripts.prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=1)

            # 1. Partial failure during Run 1 (job record written -> interrupted/frame; request.json write raises OSError).
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "pd-retry"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            req_path = out / "inputs" / "request.json"
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "drain_no_assemble": True, "_restore_operation": "frame",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            rec_path = storage / "jobs" / "j-retry.json"
            rec_path.write_text(json.dumps({
                "id": "j-retry", "kind": "film", "status": "paused", "output_dir": str(out),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            orig_write = pd.write_json

            def fail_req_once(path, value):
                if Path(path).name == "request.json":
                    raise OSError("ENOSPC on request.json")
                return orig_write(path, value)

            with patch.object(pd, "write_json", side_effect=fail_req_once):
                with self.assertRaises(OSError):
                    pd.prepare_downgrade(storage, dry_run=False)
            # Atomic write-loop rollback restores j-retry.json back to status='paused' (no split-brain left behind).
            self.assertEqual(json.loads(rec_path.read_text(encoding="utf-8"))["status"], "paused")
            self.assertEqual(json.loads(req_path.read_text(encoding="utf-8")).get("_restore_operation"), "frame")

            # Simulate a hard-crash split state on disk (status='interrupted', operation='frame', leftover _restore_operation='frame').
            rec_path.write_text(json.dumps({
                "id": "j-retry", "kind": "film", "status": "interrupted", "output_dir": str(out),
                "demo": False, "operation": "frame", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            # Run 2 (retry): must find the interrupted job, acquire lock, finish restoring request.json, and preserve status='interrupted'.
            count, ids, blockers = pd.prepare_downgrade(storage, dry_run=False)
            self.assertEqual((count, ids, blockers), (1, ["j-retry"], []))
            healed_req = json.loads(req_path.read_text(encoding="utf-8"))
            self.assertEqual(healed_req["operation"], "frame")
            self.assertNotIn("_restore_operation", healed_req)
            self.assertNotIn("drain_only", healed_req)
            self.assertNotIn("drain_no_assemble", healed_req)
            self.assertEqual(json.loads(rec_path.read_text(encoding="utf-8"))["status"], "interrupted")

            # Run 3 (idempotent): nothing left to convert.
            self.assertEqual(pd.prepare_downgrade(storage, dry_run=False), (0, [], []))

            # 2. Failed job left in split state by _restore_drain_operation_if_needed swallowing OSError: preserves status='failed' and restores request.json.
            storage2 = root / "wb2"
            (storage2 / "jobs").mkdir(parents=True)
            out2 = root / "jobs" / "pd-failed"
            (out2 / "inputs").mkdir(parents=True)
            (out2 / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out2 / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out2 / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            req2 = out2 / "inputs" / "request.json"
            req2.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out2), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            rec2 = storage2 / "jobs" / "j-failed.json"
            rec2.write_text(json.dumps({
                "id": "j-failed", "kind": "film", "status": "failed", "output_dir": str(out2),
                "demo": False, "operation": "frame", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            c2, ids2, blk2 = pd.prepare_downgrade(storage2, dry_run=False)
            self.assertEqual((c2, ids2, blk2), (1, ["j-failed"], []))
            self.assertEqual(json.loads(rec2.read_text(encoding="utf-8"))["status"], "failed")
            self.assertEqual(json.loads(req2.read_text(encoding="utf-8"))["operation"], "frame")
            self.assertNotIn("_restore_operation", json.loads(req2.read_text(encoding="utf-8")))

    def test_frame_failure_downgrade_crash_recovers_on_reload_and_symlink_request_fails_before_save(self):
        """Pass 2 red-team#2 + testing#2: crash between record save (frames) and request.json write (pipeline) recovers cleanly when state.json has frame_failures, stays rejected without frame_failures, and symlinked request.json raises before save."""
        from unittest.mock import patch
        from workbench import jobs as jobs_mod
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=1)

            # 1. Simulate hard crash between self.save(candidate[operation='frames']) and write_json(request.json[operation='frames']).
            storage = root / "wb-crash"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "ff-crash"
            (out / "inputs").mkdir(parents=True)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}, "frame_failures": ["s1-1"]}), encoding="utf-8")
            req_path = out / "inputs" / "request.json"
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "j-crash.json").write_text(json.dumps({
                "id": "j-crash", "kind": "film", "status": "running", "output_dir": str(out),
                "demo": False, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            # First verify read-only tolerance (even if heal write raises OSError, snapshot stays readable and pins 'frames').
            real_wj = jobs_mod.write_json
            with patch.object(jobs_mod, "write_json", side_effect=OSError("ro fs")):
                jobs_ro = Jobs(ROOT, storage)
                try:
                    snap_ro = jobs_ro.snapshot("j-crash", include_logs=False)
                    self.assertFalse(snap_ro.get("state_unreadable"))
                    loaded_ro, bad_ro = jobs_mod._load_validated_request(out, jobs_ro.find("j-crash"))
                    self.assertFalse(bad_ro)
                    self.assertEqual(loaded_ro["operation"], "frames")
                finally:
                    jobs_ro.close()

            # Now normal reload heals request.json on disk to operation='frames'.
            jobs_rw = Jobs(ROOT, storage)
            try:
                snap_rw = jobs_rw.snapshot("j-crash", include_logs=False)
                self.assertFalse(snap_rw.get("state_unreadable"))
                self.assertEqual(json.loads(req_path.read_text(encoding="utf-8"))["operation"], "frames")
            finally:
                jobs_rw.close()

            # 2. Negative security check: without frame_failures in state.json, rec_op='frames' vs req_op='pipeline' is STILL rejected.
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            _, bad_tamper = jobs_mod._load_validated_request(out, {"kind": "film", "demo": False, "operation": "frames", "output_dir": str(out)})
            self.assertTrue(bad_tamper)

            # 3. Symlinked inputs/request.json during _sync_completed_outputs_on_zero_exit raises OSError BEFORE self.save mutates record.
            storage_sym = root / "wb-sym"
            (storage_sym / "jobs").mkdir(parents=True)
            out_sym = root / "jobs" / "ff-sym"
            (out_sym / "inputs").mkdir(parents=True)
            (out_sym / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_sym / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out_sym / "state.json").write_text(json.dumps({"frames": {}, "segs": {}, "frame_failures": ["s1-1"]}), encoding="utf-8")
            outside = root / "outside-req.json"
            outside.write_text(json.dumps({"keep": True}), encoding="utf-8")
            os.symlink(outside, out_sym / "inputs" / "request.json")
            rec_sym_path = storage_sym / "jobs" / "j-sym.json"
            rec_sym_path.write_text(json.dumps({
                "id": "j-sym", "kind": "film", "status": "failed", "output_dir": str(out_sym),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            jobs_sym = Jobs(ROOT, storage_sym)
            try:
                pipe_req = {
                    "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                    "output_dir": str(out_sym), "film": film_doc, "lang": "en",
                }
                with self.assertRaises(OSError):
                    jobs_sym._sync_completed_outputs_on_zero_exit(pipe_req, jobs_sym.find("j-sym"), "en", best_effort=False)
                self.assertEqual(json.loads(rec_sym_path.read_text(encoding="utf-8"))["operation"], "pipeline")
                self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), {"keep": True})
            finally:
                jobs_sym.close()


class ShipPass3AndStep11All12BlockersRegressionsTest(unittest.TestCase):
    """Regressions reproducing all 12 Pass 3 + Step 11 blocking findings before fix and verifying them after fix."""

    def test_01_frame_failure_split_crash_resume_and_reference_endpoints_succeed(self):
        """Item 1: Unhealed frame_failures split-crash allows /resume, /characters/0, /frames/s1-1/references/0, and heals on settled reload."""
        from unittest.mock import patch
        from workbench import jobs as jobs_mod
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text("APIMART_API_KEY=am-key-12345678\nRUNNINGHUB_API_KEY=rh-key-12345678\n", encoding="utf-8")
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "ff-split-1"
            (out / "inputs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"error": "apimart failed"}},
                "segs": {},
                "frame_failures": ["s1-1"],
            }), encoding="utf-8")
            req_path = out / "inputs" / "request.json"
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "ff1.json").write_text(json.dumps({
                "id": "ff1", "kind": "film", "status": "running", "output_dir": str(out),
                "demo": False, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            orig_write_json = jobs_mod.write_json

            def fail_req_once(path, value):
                if Path(path).name == "request.json":
                    raise OSError("read-only inputs during first startup")
                return orig_write_json(path, value)

            # Startup 1 fails to rewrite request.json, persisting status='interrupted' while request.json remains 'pipeline'.
            with patch.object(jobs_mod, "write_json", side_effect=fail_req_once):
                app = create_app(storage, env_path)
            self.addCleanup(app.extensions["jobs"].close)
            self.assertEqual(json.loads(req_path.read_text(encoding="utf-8"))["operation"], "pipeline")
            self.assertEqual(app.extensions["jobs"].find("ff1")["status"], "interrupted")

            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}
            snap = client.get("/api/jobs/ff1", headers=headers).get_json()
            self.assertFalse(snap["state_unreadable"])
            self.assertTrue(snap["can_resume_video"])

            # All three endpoints must succeed even while request.json is still unhealed ('pipeline').
            r_char = client.get("/api/jobs/ff1/characters/0", headers=headers)
            self.assertEqual(r_char.status_code, 200)
            r_char.close()
            r_fref = client.get("/api/jobs/ff1/frames/s1-1/references/0", headers=headers)
            self.assertEqual(r_fref.status_code, 200)
            r_fref.close()
            with patch.object(app.extensions["jobs"], "launch"):
                r_res = client.post("/api/jobs/ff1/resume", json={}, headers=headers)
            self.assertEqual(r_res.status_code, 200, r_res.get_data(as_text=True))
            self.assertEqual(json.loads(req_path.read_text(encoding="utf-8"))["operation"], "frames")
            app.extensions["jobs"].close()

            # Startup 2 on an unhealed settled ('interrupted') record automatically heals request.json to 'frames'.
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "ff1.json").write_text(json.dumps({
                "id": "ff1", "kind": "film", "status": "interrupted", "output_dir": str(out),
                "demo": False, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            reloaded = jobs_mod.Jobs(ROOT, storage)
            self.addCleanup(reloaded.close)
            self.assertEqual(json.loads(req_path.read_text(encoding="utf-8"))["operation"], "frames")

    def test_02_retrieve_only_clears_stale_restore_operation_and_prepare_downgrade_requires_unapplied_frame_edit(self):
        """Item 2: retrieve_only clears stale _restore_operation when frame-edit draft is discarded; prepare_downgrade & _restore_drain_operation never force operation='frame' without unapplied frame-edit.json."""
        from unittest.mock import patch
        import scripts.prepare_downgrade as pd
        from workbench import jobs as jobs_mod
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=2)

            # A) resume(intent='retrieve_only') starting from restore_drain_match with failed frame-edit.json strips _restore_operation.
            st_a = root / "wb-a"
            (st_a / "jobs").mkdir(parents=True)
            out_a = root / "jobs" / "drain-leak"
            (out_a / "inputs").mkdir(parents=True)
            (out_a / "frames").mkdir(parents=True)
            (out_a / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_a / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out_a / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "p", "task": "t-fail", "task_failed": True, "error": "boom", "applied": False,
            }), encoding="utf-8")
            (out_a / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"file": str(out_a / "frames" / "s1-1.png"), "cny": 0.1}},
                "segs": {"0": {"task": "rh-live-seg0", "submitted": 1.0, "provider": "runninghub"}},
            }), encoding="utf-8")
            (out_a / "frames" / "s1-1.png").write_bytes(b"PNG")
            (out_a / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out_a), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (st_a / "jobs" / "ja.json").write_text(json.dumps({
                "id": "ja", "kind": "film", "status": "paused", "output_dir": str(out_a),
                "demo": False, "operation": "frame", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            runner_a = Jobs(ROOT, st_a)
            self.addCleanup(runner_a.close)
            with patch("shutil.which", return_value="/fake/ffmpeg"), patch.object(runner_a, "launch"):
                runner_a.resume("ja", {"RUNNINGHUB_API_KEY": "rh-key-12345678", "APIMART_API_KEY": "am-key-12345678"}, intent="retrieve_only")
            self.assertFalse((out_a / "inputs" / "frame-edit.json").exists())
            req_after = json.loads((out_a / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertNotIn("_restore_operation", req_after)

            # B) prepare_downgrade with stale _restore_operation='frame' and missing OR applied frame-edit.json preserves operation='pipeline'.
            st_b = root / "wb-b"
            (st_b / "jobs").mkdir(parents=True)
            for idx, fe_payload in enumerate((None, {"key": "s1-1", "applied": True})):
                out_b = root / "jobs" / f"stale-pd-{idx}"
                (out_b / "inputs").mkdir(parents=True)
                (out_b / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
                (out_b / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                if fe_payload is not None:
                    (out_b / "inputs" / "frame-edit.json").write_text(json.dumps(fe_payload), encoding="utf-8")
                (out_b / "inputs" / "request.json").write_text(json.dumps({
                    "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                    "drain_only": True, "_restore_operation": "frame",
                    "output_dir": str(out_b), "film": film_doc, "lang": "en",
                }), encoding="utf-8")
                (st_b / "jobs" / f"jb{idx}.json").write_text(json.dumps({
                    "id": f"jb{idx}", "kind": "film", "status": "paused", "output_dir": str(out_b),
                    "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
                }), encoding="utf-8")
            cnt_b, ids_b, blk_b = pd.prepare_downgrade(st_b, dry_run=False)
            self.assertEqual((cnt_b, sorted(ids_b), blk_b), (2, ["jb0", "jb1"], []))
            for idx in range(2):
                rec_b = json.loads((st_b / "jobs" / f"jb{idx}.json").read_text(encoding="utf-8"))
                req_b = json.loads((root / "jobs" / f"stale-pd-{idx}" / "inputs" / "request.json").read_text(encoding="utf-8"))
                self.assertEqual(rec_b["operation"], "pipeline")
                self.assertEqual(req_b["operation"], "pipeline")
                self.assertNotIn("_restore_operation", req_b)
                self.assertNotIn("drain_only", req_b)

            # C) _restore_drain_operation_if_needed with missing frame-edit.json strips stale _restore_operation without forcing operation='frame'.
            out_c = root / "jobs" / "stale-restore-fn"
            (out_c / "inputs").mkdir(parents=True)
            (out_c / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out_c), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            rec_c = {"id": "jc", "kind": "film", "demo": False, "operation": "pipeline", "output_dir": str(out_c)}
            jobs_mod.Jobs._restore_drain_operation_if_needed(out_c, rec_c)
            self.assertEqual(rec_c["operation"], "pipeline")
            req_c_after = json.loads((out_c / "inputs" / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_c_after["operation"], "pipeline")
            self.assertNotIn("_restore_operation", req_c_after)

    def test_03_restart_crash_between_record_save_and_request_write_recovers_cleanly(self):
        """Item 3: Jobs.restart() persists queued record before request.json so SIGKILL or double I/O failure between the two writes self-heals on restart."""
        from unittest.mock import patch
        from workbench import jobs as jobs_mod
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "restart-crash"
            (out / "inputs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            orig_req = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(orig_req), encoding="utf-8")
            rec_path = storage / "jobs" / "rc1.json"
            rec_path.write_text(json.dumps({
                "id": "rc1", "kind": "film", "status": "succeeded", "output_dir": str(out),
                "demo": True, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner = Jobs(ROOT, storage)
            self.addCleanup(runner.close)
            orig_write = jobs_mod.write_json
            orig_save = runner.save
            write_order = []

            def fail_req_and_rollback(path, value):
                write_order.append(Path(path).name)
                if Path(path).name == "request.json":
                    raise OSError("simulated ENOSPC on request.json")
                return orig_write(path, value)

            save_calls = {"n": 0}

            def save_first_fail_rollback(rec):
                save_calls["n"] += 1
                if save_calls["n"] == 1:
                    write_order.append("record.json")
                    return orig_save(rec)
                raise OSError("simulated ENOSPC on rollback save")

            with patch.object(runner, "save", side_effect=save_first_fail_rollback), \
                 patch.object(jobs_mod, "write_json", side_effect=fail_req_and_rollback), \
                 patch.object(runner, "launch"):
                with self.assertRaises(OSError):
                    runner.restart(runner.find("rc1"), {**orig_req, "operation": "pipeline"}, {})

            # Record was persisted BEFORE request.json, and failed rollback was logged (not silently swallowed).
            self.assertEqual(write_order[0], "record.json")
            self.assertIn("request.json", write_order)
            self.assertIn("[WARN]", (storage / "jobs" / "rc1.log").read_text(encoding="utf-8"))
            # Disk has status='queued', operation='pipeline' while request.json still has operation='frames'.
            mid_rec = json.loads(rec_path.read_text(encoding="utf-8"))
            self.assertEqual(mid_rec["status"], "queued")
            self.assertEqual(mid_rec["operation"], "pipeline")
            self.assertEqual(json.loads((out / "inputs" / "request.json").read_text(encoding="utf-8"))["operation"], "frames")
            runner.close()

            # Next Workbench startup heals the interrupted restart cleanly back to succeeded/frames.
            healed = Jobs(ROOT, storage)
            self.addCleanup(healed.close)
            healed_rec = healed.find("rc1")
            self.assertEqual(healed_rec["status"], "succeeded")
            self.assertEqual(healed_rec["operation"], "frames")
            self.assertNotIn("restart_prev_operation", healed_rec)
            snap = healed.snapshot("rc1", include_logs=False)
            self.assertFalse(snap["state_unreadable"])

    def test_04_resume_preserves_edit_files_when_restart_save_fails(self):
        """Item 4: Jobs.resume rolls back deleted frame-edit.json / segment-edit.json and state.json when restart save fails."""
        from unittest.mock import patch
        import scripts.prepare_downgrade as pd
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text("RUNNINGHUB_API_KEY=rh-key-12345678\nAPIMART_API_KEY=am-key-12345678\n", encoding="utf-8")
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)

            # Frame-op job with inflight segment task and failed frame-edit.json.
            out_f = root / "jobs" / "res-rb-frame"
            (out_f / "inputs").mkdir(parents=True)
            (out_f / "frames").mkdir(parents=True)
            (out_f / "frames" / "s1-1.png").write_bytes(b"PNG")
            (out_f / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_f / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            fe_orig = {"key": "s1-1", "prompt": "edited", "task": "tf-1", "task_failed": True, "error": "err", "applied": False}
            (out_f / "inputs" / "frame-edit.json").write_text(json.dumps(fe_orig), encoding="utf-8")
            (out_f / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"file": str(out_f / "frames" / "s1-1.png"), "cny": 0.1}},
                "segs": {"0": {"task": "rh-seg0", "submitted": 1.0, "provider": "runninghub"}},
            }), encoding="utf-8")
            (out_f / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "frame",
                "output_dir": str(out_f), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "rf1.json").write_text(json.dumps({
                "id": "rf1", "kind": "film", "status": "failed", "output_dir": str(out_f),
                "demo": False, "operation": "frame", "state_seeded": True, "has_unsettled_tasks": True,
                "state_unreadable": False, "lang": "en",
            }), encoding="utf-8")

            # Segment-op job with inflight segment task and unapplied segment-edit.json.
            out_s = root / "jobs" / "res-rb-seg"
            (out_s / "inputs" / "segment-rev1").mkdir(parents=True)
            (out_s / "frames").mkdir(parents=True)
            (out_s / "frames" / "s1-1.png").write_bytes(b"PNG")
            (out_s / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_s / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            se_orig = {"number": 1, "revision": "rev1", "applied": False, "previous": {}, "error": "failed"}
            (out_s / "inputs" / "segment-edit.json").write_text(json.dumps(se_orig), encoding="utf-8")
            (out_s / "inputs" / "segment-rev1" / "state.json").write_text(json.dumps({"segs": {"0": {"error": "failed"}}}), encoding="utf-8")
            (out_s / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"file": str(out_s / "frames" / "s1-1.png"), "cny": 0.1}},
                "segs": {"0": {"task": "rh-seg0-live", "submitted": 1.0, "provider": "runninghub"}},
            }), encoding="utf-8")
            (out_s / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "segment", "segment": 1,
                "output_dir": str(out_s), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "rs1.json").write_text(json.dumps({
                "id": "rs1", "kind": "film", "status": "failed", "output_dir": str(out_s),
                "demo": False, "operation": "segment", "state_seeded": True, "has_unsettled_tasks": True,
                "state_unreadable": False, "lang": "en",
            }), encoding="utf-8")

            app = create_app(storage, env_path)
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

            for jid, edit_path, expected_edit in (
                ("rf1", out_f / "inputs" / "frame-edit.json", fe_orig),
                ("rs1", out_s / "inputs" / "segment-edit.json", se_orig),
            ):
                with patch("shutil.which", return_value="/fake/ffmpeg"), \
                     patch.object(runner, "save", side_effect=OSError("transient disk error")), \
                     patch.object(runner, "launch"):
                    r_fail = client.post(f"/api/jobs/{jid}/resume", json={"intent": "retrieve_only"}, headers=headers)
                self.assertEqual(r_fail.status_code, 500)
                self.assertTrue(edit_path.is_file(), f"{edit_path} must be restored on rollback")
                self.assertEqual(json.loads(edit_path.read_text(encoding="utf-8")), expected_edit)
                snap = client.get(f"/api/jobs/{jid}", headers=headers).get_json()
                self.assertFalse(snap["state_unreadable"])
                with patch("shutil.which", return_value="/fake/ffmpeg"), patch.object(runner, "launch"):
                    r_ok = client.post(f"/api/jobs/{jid}/resume", json={"intent": "retrieve_only"}, headers=headers)
                self.assertEqual(r_ok.status_code, 200, r_ok.get_data(as_text=True))
                # Settle this mocked-launch job before testing the next job in the single-worker runner.
                runner.find(jid)["status"] = "paused"
                runner.save(runner.find(jid))

            # Verify prepare_downgrade is not broken by missing edit files when rollback occurs on a fresh job.
            runner.close()
            _, _, blockers = pd.prepare_downgrade(storage, dry_run=True)
            self.assertFalse(any("without inputs/frame-edit.json" in b or "without inputs/segment-edit.json" in b for b in blockers), blockers)

    def test_05_edit_frame_continue_film_and_video_op_roll_back_companion_files_on_restart_failure(self):
        """Item 5: edit_frame, continue_film, and start_video_operation roll back newly written companion files when restart fails."""
        from unittest.mock import patch
        from PIL import Image
        from workbench.server import create_app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text("RUNNINGHUB_API_KEY=rh-key-12345678\nAPIMART_API_KEY=am-key-12345678\n", encoding="utf-8")
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)

            out = root / "jobs" / "companion-rb"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            Image.new("RGB", (64, 64), "#224466").save(out / "frames" / "s1-1.png")
            (out / "inputs" / "demo-film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out / "inputs" / "demo-frames.json").write_text(json.dumps({
                "frames": {"s1-1": {"prompt": "orig", "file": str(out / "frames" / "s1-1.png"), "cny": 0}}
            }), encoding="utf-8")
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "cr1.json").write_text(json.dumps({
                "id": "cr1", "kind": "film", "status": "succeeded", "output_dir": str(out),
                "demo": True, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            app = create_app(storage, env_path)
            self.addCleanup(app.extensions["jobs"].close)
            runner = app.extensions["jobs"]
            client = app.test_client()
            headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

            snap0 = client.get("/api/jobs/cr1", headers=headers).get_json()
            self.assertTrue(snap0["can_continue"])
            self.assertTrue(snap0["review"]["ready"])
            rev_ver = snap0["review"]["version"]

            # A) edit_frame failure rolls back newly written inputs/frame-edit.json so job does not deadlock.
            with patch.object(runner, "save", side_effect=OSError("disk full")), patch.object(runner, "launch"):
                r_ef = client.post("/api/jobs/cr1/frames/s1-1", json={"prompt": "new prompt"}, headers=headers)
            self.assertEqual(r_ef.status_code, 500)
            self.assertFalse((out / "inputs" / "frame-edit.json").exists())
            snap_after_ef = client.get("/api/jobs/cr1", headers=headers).get_json()
            self.assertTrue(snap_after_ef["can_continue"])
            self.assertTrue(snap_after_ef["review"]["ready"])

            # B) continue_film failure rolls back premature confirmed_version in inputs/review.json.
            with patch.object(runner, "save", side_effect=OSError("disk full")), patch.object(runner, "launch"):
                r_ct = client.post(
                    "/api/jobs/cr1/continue",
                    json={"approved": True, "review_version": rev_ver},
                    headers=headers,
                )
            self.assertEqual(r_ct.status_code, 500)
            rev_disk = json.loads((out / "inputs" / "review.json").read_text(encoding="utf-8"))
            self.assertNotIn("confirmed_version", rev_disk)

            # C) start_video_operation(operation='segment') failure removes orphaned segment-edit.json & staged dir.
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": [], "confirmed_version": rev_ver}), encoding="utf-8")
            (out / "clips").mkdir(parents=True, exist_ok=True)
            (out / "clips" / "seg1.mp4").write_bytes(b"MP4")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {"0": {"file": str(out / "clips" / "seg1.mp4"), "cny": 0, "zh": "src", "h3": "h3"}}}), encoding="utf-8")
            runner.find("cr1")["operation"] = "pipeline"
            runner.save(runner.find("cr1"))
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            runner.invalidate_summary_cache("cr1")
            snap_seg = client.get("/api/jobs/cr1", headers=headers).get_json()
            seg_card = snap_seg["segments"][0]
            with patch.object(runner, "save", side_effect=OSError("disk full")), patch.object(runner, "launch"):
                r_seg = client.post(
                    "/api/jobs/cr1/segments/1/regenerate",
                    json={"version": seg_card["version"]},
                    headers=headers,
                )
            self.assertEqual(r_seg.status_code, 500, r_seg.get_data(as_text=True))
            self.assertFalse((out / "inputs" / "segment-edit.json").exists())
            self.assertEqual(list((out / "inputs").glob("segment-*")), [])

            # D) start_video_operation(operation='assemble') failure removes orphaned assembly-edit.json.
            asm_ver = snap_seg["assembly"]["version"]
            with patch.object(runner, "save", side_effect=OSError("disk full")), patch.object(runner, "launch"):
                r_asm = client.post(
                    "/api/jobs/cr1/assemble",
                    json={"version": asm_ver},
                    headers=headers,
                )
            self.assertEqual(r_asm.status_code, 500, r_asm.get_data(as_text=True))
            self.assertFalse((out / "inputs" / "assembly-edit.json").exists())

    def test_06_colab_logs_redact_secrets_straddling_64k_reader_boundary(self):
        """Item 6: _run_command and _run_drivemount_once redact secrets straddling MAX_READER_LINE_BYTES before truncation."""
        import io
        from unittest.mock import Mock, patch
        from h3ref import colab_runtime

        secret = "sk-colab-boundary-SECRET9876543210"
        near_prefix = secret[:-1]  # Missing only last char inside 64 KiB boundary!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = colab_runtime.ColabRuntimeManager(
                root / "rt",
                redactor=lambda s: s.replace(secret, "[REDACTED]"),
            )
            pad = "A" * (colab_runtime.MAX_READER_LINE_BYTES - len(near_prefix))
            line = pad + secret + "TAIL" * 32 + "\n"

            # 1) _run_command reader path.
            fake_proc = Mock()
            fake_proc.stdout = io.StringIO(line)
            fake_proc.stdin = None
            fake_proc.poll.return_value = 0
            fake_proc.wait.return_value = 0
            fake_proc.returncode = 0
            with patch.object(colab_runtime.subprocess, "Popen", return_value=fake_proc):
                rc, collected = mgr._run_command("colab", "oauth", ["exec", "-s", "s1"], environ={"H3_LANG": "en"})
            self.assertEqual(rc, 0)
            self.assertNotIn(near_prefix, collected)
            self.assertNotIn(secret, collected)
            self.assertIn("[REDACTED]", collected)
            self.assertIn("[truncated]", collected)
            logs_joined = "\n".join(mgr._slot("primary").logs)
            self.assertNotIn(near_prefix, logs_joined)
            self.assertIn("[REDACTED]", logs_joined)

            # 2) _run_drivemount_once reader path.
            mgr._slot("primary").logs.clear()
            fake_dm = Mock()
            fake_dm.stdout = io.StringIO(line)
            fake_dm.stdin = Mock()
            fake_dm.poll.return_value = 0
            fake_dm.wait.return_value = 0
            fake_dm.returncode = 0
            with patch.object(colab_runtime.subprocess, "Popen", return_value=fake_dm):
                rc_dm, out_dm, _ = mgr._run_drivemount_once("colab", "oauth", "s1", {"H3_LANG": "en"})
            self.assertEqual(rc_dm, 0)
            self.assertNotIn(near_prefix, out_dm)
            self.assertNotIn(secret, out_dm)
            self.assertIn("[REDACTED]", out_dm)
            dm_logs = "\n".join(mgr._slot("primary").logs)
            self.assertNotIn(near_prefix, dm_logs)
            self.assertIn("[REDACTED]", dm_logs)

    @unittest.skipIf(os.name == "nt", "POSIX dir_fd TOCTOU symlink-swap test")
    def test_07_write_control_file_pins_inputs_dirfd_against_toctou_symlink_swap(self):
        """Item 7: write_control_file pins inputs dir_fd so swapping job_dir/inputs to a symlink mid-write never redirects to victim dir."""
        from unittest.mock import patch
        from h3ref import control as h3_control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_dir = root / "job-toctou"
            orig_inputs = job_dir / "inputs"
            orig_inputs.mkdir(parents=True)
            moved_inputs = root / "orig-inputs-moved"
            victim_dir = root / "victim"
            victim_dir.mkdir()
            victim_ctrl = victim_dir / "control.json"
            victim_ctrl.write_text(json.dumps({"victim": True}), encoding="utf-8")

            real_open = os.open
            swapped = {"done": False}

            def swap_inputs_on_tmp_open(path, flags, *args, **kwargs):
                if not swapped["done"] and ".control." in str(path):
                    swapped["done"] = True
                    orig_inputs.rename(moved_inputs)
                    os.symlink(victim_dir, orig_inputs)
                return real_open(path, flags, *args, **kwargs)

            with patch.object(h3_control.os, "open", side_effect=swap_inputs_on_tmp_open):
                h3_control.write_control_file(job_dir, {"action": "pause", "operation_id": "op-toctou"})

            self.assertTrue(swapped["done"])
            # Victim directory MUST remain untouched; write landed in the original pinned directory inode.
            self.assertEqual(json.loads(victim_ctrl.read_text(encoding="utf-8")), {"victim": True})
            self.assertEqual(
                json.loads((moved_inputs / "control.json").read_text(encoding="utf-8"))["action"],
                "pause",
            )

    def test_08_demo_byte_budget_accounts_for_json_escaping_and_strict_frame_records_refuses_corrupt_overwrite(self):
        """Item 8: _validate_request_json_size counts JSON escaping expansion in look/style/setting/speech, and strict frame_records refuses unreadable demo-frames.json."""
        from workbench import jobs as jobs_mod
        from workbench.i18n import InputError
        from workbench.storyboard import frame_records

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=100)
            # 55 KiB of backslashes: raw 55 KiB * 100 = 5.5 MB (< 9.5 MB), but JSON-escaped 110 KiB * 100 = 11 MB (> 10 MiB!).
            film_doc["look"] = "\\" * 55_000
            req = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(root / "demo-over"), "film": film_doc, "lang": "en",
            }
            with self.assertRaises(InputError):
                jobs_mod._validate_request_json_size(req)

            # Corrupt/unreadable demo-frames.json raises under strict=True instead of silently returning {}.
            out_corrupt = root / "demo-corrupt"
            (out_corrupt / "inputs").mkdir(parents=True)
            (out_corrupt / "inputs" / "demo-frames.json").write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(OSError):
                frame_records({"output_dir": str(out_corrupt), "demo": True}, strict=True)

    @unittest.skipIf(os.name == "nt", "POSIX detached child worker.lock stop test")
    def test_09_posix_stop_fails_cleanup_when_detached_child_still_holds_worker_lock(self):
        """Item 9: POSIX /stop returns HTTP 500 cleanup_failed (not 200 stopped) when a detached child still holds worker.lock."""
        import signal
        from unittest.mock import patch
        from workbench import jobs as jobs_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out-detached"
            (out / "inputs").mkdir(parents=True)
            pid_file = root / "detached.pid"
            ready_file = root / "ready.flag"
            worker = root / "detacher.py"
            worker.write_text(
                "import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                "start_new_session=True, close_fds=False)\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
                f"open({str(ready_file)!r}, 'w').write('ready')\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            runner = jobs_mod.Jobs(root, root / "storage")
            self.addCleanup(runner.close)

            def _kill_detached():
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
                    except (OSError, ValueError):
                        pass

            self.addCleanup(_kill_detached)
            rec = {
                "id": "det1", "kind": "one", "demo": True, "output_dir": str(out),
                "created_at": "2026-12-03T00:00:00+0000", "status": "queued", "error": None,
                "lang": "en", "operation": "pipeline", "operation_id": "op-det1",
            }
            runner.records["det1"] = rec
            req = {"kind": "one", "demo": True, "output_dir": str(out), "lang": "en", "operation": "pipeline"}
            with patch.object(jobs_mod, "command", return_value=[sys.executable, "-u", str(worker)]):
                runner.launch(rec, req, {})
                deadline = time.monotonic() + 5.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists(), "worker did not spawn detached child in time")
                code, payload = runner.stop("det1", operation_id="op-det1", wait_seconds=6.0)

            self.assertEqual(code, 500, payload)
            self.assertEqual(payload["status"], "failed")
            self.assertTrue(payload["cleanup_failed"])
            self.assertEqual(jobs_mod.probe_worker_lock(out), "held")
            with self.assertRaises(jobs_mod.JobControlStateError):
                runner.stop("det1", operation_id="op-det1", wait_seconds=1.0)

            # Once the detached grandchild exits, worker.lock unlocks and available() clears cleanup_failed.
            _kill_detached()
            deadline = time.monotonic() + 5.0
            while jobs_mod.probe_worker_lock(out) != "unlocked" and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(jobs_mod.probe_worker_lock(out), "unlocked")
            runner.available()
            self.assertFalse(runner.find("det1").get("cleanup_failed"))

    def test_10_non_finite_frame_cost_is_sanitized_in_poll_and_storyboard_snapshot(self):
        """Item 10: Non-finite APIMart cost ('NaN'/'Infinity') is sanitized in frames.poll and storyboard/segment snapshots so JSON stays strictly RFC 8259 valid."""
        from unittest.mock import patch
        from h3ref import frames as frames_mod
        from workbench.server import create_app

        # A) frames.poll() sanitizes "NaN" and "Infinity" cost strings to None.
        for bad_cost in ("NaN", "Infinity", "-Infinity", "not-a-num"):
            fake_resp = {
                "data": {
                    "status": "completed",
                    "cost": bad_cost,
                    "result": {"images": [{"url": ["https://example.test/frame.png"]}]},
                }
            }
            with patch.object(frames_mod.http, "request", return_value=fake_resp), \
                 patch.object(frames_mod.config, "apimart_key", return_value="am-key"):
                res = frames_mod.poll("task-nan")
            self.assertEqual(res["state"], "done")
            self.assertIsNone(res["cny"], f"bad_cost={bad_cost!r} produced non-None cny={res['cny']!r}")

        # B) Pre-existing NaN/Infinity in state.json produces strict JSON (no NaN/Infinity tokens) from GET /api/jobs/<id>.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_path = root / ".env"
            env_path.write_text("APIMART_API_KEY=am-key-12345678\n", encoding="utf-8")
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "nan-snap"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            (out / "frames" / "s1-1.png").write_bytes(b"PNG")
            film_doc = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            (out / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            # Write raw JSON with NaN/Infinity literals directly into state.json.
            (out / "state.json").write_text(
                '{"frames": {"s1-1": {"file": ' + json.dumps(str(out / "frames" / "s1-1.png")) + ', "cny": NaN}}, '
                '"segs": {"0": {"cny": Infinity, "run_s": NaN}}}',
                encoding="utf-8",
            )
            (storage / "jobs" / "nan1.json").write_text(json.dumps({
                "id": "nan1", "kind": "film", "status": "succeeded", "output_dir": str(out),
                "demo": False, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            app = create_app(storage, env_path)
            self.addCleanup(app.extensions["jobs"].close)
            client = app.test_client()
            resp = client.get("/api/jobs/nan1", headers={"X-Workbench": "1", "Accept-Language": "en"})
            self.assertEqual(resp.status_code, 200)

            def _reject_non_finite(tok):
                raise ValueError(f"Non-standard JSON token emitted: {tok}")

            parsed = json.loads(resp.get_data(as_text=True), parse_constant=_reject_non_finite)
            self.assertIsNone(parsed["storyboard"][0]["cny"])

    def test_11_colab_bounded_collector_pins_traceback_across_middle_truncation(self):
        """Item 11: _BoundedTextCollector pins mid-stream Python tracebacks so remote failures with rc=0 are never misclassified as success."""
        from h3ref import colab_runtime

        collector = colab_runtime._BoundedTextCollector(max_bytes=4096)
        collector.append(("HEAD-LINE " * 40 + "\n") * 8)
        collector.append(
            "Traceback (most recent call last):\n"
            "  File \"<stdin>\", line 4, in <module>\n"
            "RuntimeError: remote kernel exploded\n"
        )
        collector.append(("TAIL-NOISE " * 40 + "\n") * 40)
        collected = collector.text()
        self.assertIn("...[output truncated]...", collected)
        self.assertIn("Traceback (most recent call last)", collected)
        self.assertIn("RuntimeError: remote kernel exploded", collected)

    @unittest.skipIf(os.name == "nt", "POSIX RLIMIT_NOFILE / worker.lock EMFILE test")
    def test_12_prepare_downgrade_does_not_exhaust_fds_across_many_historical_jobs(self):
        """Item 12: prepare_downgrade uses O(1) worker.lock fds during scan and succeeds under tight RLIMIT_NOFILE over many historical jobs."""
        import resource
        import subprocess
        from unittest.mock import patch
        import scripts.prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / ".workbench"
            (storage / "jobs").mkdir(parents=True)
            for i in range(60):
                out_i = root / "jobs" / f"hist-{i}"
                (out_i / "inputs").mkdir(parents=True)
                (out_i / "inputs" / "worker.lock").write_bytes(b"")
                (out_i / "state.json").write_text(json.dumps({"cny": 0}), encoding="utf-8")
                (storage / "jobs" / f"h{i:03d}.json").write_text(json.dumps({
                    "id": f"h{i:03d}", "kind": "one", "demo": True, "status": "succeeded",
                    "output_dir": str(out_i), "operation": "pipeline", "lang": "en",
                    "has_unsettled_tasks": False, "state_unreadable": False,
                }), encoding="utf-8")
            for p_idx in range(2):
                out_p = root / "jobs" / f"paused-{p_idx}"
                (out_p / "inputs").mkdir(parents=True)
                (out_p / "inputs" / "worker.lock").write_bytes(b"")
                (out_p / "state.json").write_text(json.dumps({}), encoding="utf-8")
                (storage / "jobs" / f"p{p_idx}.json").write_text(json.dumps({
                    "id": f"p{p_idx}", "kind": "one", "demo": True, "status": "paused",
                    "output_dir": str(out_p), "operation": "pipeline", "lang": "en",
                    "has_unsettled_tasks": False, "state_unreadable": False,
                }), encoding="utf-8")

            # A) Run scripts/prepare_downgrade.py in a subprocess capped at RLIMIT_NOFILE=48 (< 62 jobs!).
            def _cap_fds():
                soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                resource.setrlimit(resource.RLIMIT_NOFILE, (min(48, soft), hard))

            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "prepare_downgrade.py"), "--storage", str(storage)],
                capture_output=True,
                text=True,
                preexec_fn=_cap_fds,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            for p_idx in range(2):
                self.assertEqual(
                    json.loads((storage / "jobs" / f"p{p_idx}.json").read_text(encoding="utf-8"))["status"],
                    "interrupted",
                )

            # B) Peak concurrently open worker.lock handles via _acquire_posix_worker_lock is <= 1.
            (storage / "jobs" / "p0.json").write_text(json.dumps({
                "id": "p0", "kind": "one", "demo": True, "status": "paused",
                "output_dir": str(root / "jobs" / "paused-0"), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")
            (storage / "jobs" / "p1.json").write_text(json.dumps({
                "id": "p1", "kind": "one", "demo": True, "status": "paused",
                "output_dir": str(root / "jobs" / "paused-1"), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")
            real_acq = pd._acquire_posix_worker_lock
            active = {"cur": 0, "peak": 0}

            class _TrackedHandle:
                def __init__(self, inner):
                    self._inner = inner
                    active["cur"] += 1
                    active["peak"] = max(active["peak"], active["cur"])

                def close(self):
                    if self._inner is not None:
                        inner, self._inner = self._inner, None
                        active["cur"] -= 1
                        return inner.close()

            def _spy_acq(out_dir):
                h = real_acq(out_dir)
                return _TrackedHandle(h) if h is not None else None

            with patch.object(pd, "_acquire_posix_worker_lock", side_effect=_spy_acq):
                cnt, ids, blk = pd.prepare_downgrade(storage, dry_run=False)
            self.assertEqual((cnt, sorted(ids), blk), (2, ["p0", "p1"], []))
            self.assertEqual(active["cur"], 0)
            self.assertLessEqual(active["peak"], 1)


class ShipStep7FinalEdgeCoverageTest(unittest.TestCase):
    """Step 7 coverage audit additions for uncovered edge branches in Pass 3 / Step 11 fixes."""

    # Value: protects=h3ref/control.py unlink_control_file POSIX dir_fd S_ISLNK leaf guard and TOCTOU directory-inode pinning; fails_when=unlink_control_file unlinks a symlinked control.json leaf or follows a mid-call inputs/ symlink swap to delete victim/control.json; why_new=test_07 only covers write_control_file TOCTOU and earlier unlink_control_file tests only use symlinked inputs/ or ancestors, leaving the new POSIX dir_fd S_ISLNK leaf check and unlink dir_fd pinning untested; seam=none; no_claim=Windows reparse-point unlink semantics (POSIX dir_fd only)
    @unittest.skipIf(os.name == "nt", "POSIX dir_fd symlink-leaf and TOCTOU unlink test")
    def test_unlink_control_file_dirfd_refuses_symlink_leaf_and_pins_toctou_swap(self):
        from unittest.mock import patch
        from h3ref import control as h3_control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Regular control.json is unlinked cleanly; symlinked control.json leaf is left untouched along with target.
            job_leaf = root / "job-leaf"
            (job_leaf / "inputs").mkdir(parents=True)
            reg_ctrl = job_leaf / "inputs" / "control.json"
            reg_ctrl.write_text(json.dumps({"action": "pause"}), encoding="utf-8")
            h3_control.unlink_control_file(job_leaf)
            self.assertFalse(reg_ctrl.exists())

            outside = root / "outside-keep.json"
            outside.write_text(json.dumps({"keep": True}), encoding="utf-8")
            os.symlink(outside, reg_ctrl)
            h3_control.unlink_control_file(job_leaf)
            self.assertTrue(reg_ctrl.is_symlink(), "unlink_control_file must refuse symlinked control.json leaf")
            self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), {"keep": True})

            # 2. TOCTOU swap of job_dir/inputs -> victim_dir between lstat and unlink leaves victim/control.json intact.
            job_toctou = root / "job-unlink-toctou"
            orig_inputs = job_toctou / "inputs"
            orig_inputs.mkdir(parents=True)
            (orig_inputs / "control.json").write_text(json.dumps({"action": "pause"}), encoding="utf-8")
            moved_inputs = root / "orig-inputs-moved"
            victim_dir = root / "victim"
            victim_dir.mkdir()
            victim_ctrl = victim_dir / "control.json"
            victim_ctrl.write_text(json.dumps({"victim": True}), encoding="utf-8")

            real_lstat = os.lstat
            swapped = {"done": False}

            def swap_inputs_on_lstat(path, *args, **kwargs):
                res = real_lstat(path, *args, **kwargs)
                if not swapped["done"] and str(path) == "control.json" and kwargs.get("dir_fd") is not None:
                    swapped["done"] = True
                    orig_inputs.rename(moved_inputs)
                    os.symlink(victim_dir, orig_inputs)
                return res

            with patch.object(h3_control.os, "lstat", side_effect=swap_inputs_on_lstat):
                h3_control.unlink_control_file(job_toctou)

            self.assertTrue(swapped["done"])
            self.assertTrue(victim_ctrl.is_file(), "Victim control.json must not be deleted on inputs/ symlink swap")
            self.assertEqual(json.loads(victim_ctrl.read_text(encoding="utf-8")), {"victim": True})
            self.assertFalse((moved_inputs / "control.json").exists(), "Original pinned directory control.json must be unlinked")

    # Value: protects=h3ref/colab_runtime.py _run_drivemount_once overlap exhaustion into discarding=True, post-discard Drive prompt detection, and EOF redaction while pending_head is active; fails_when=a >64KiB+4KiB line fails to redact a straddling secret or swallows the Drive auth prompt while discarding, or EOF during overlap leaks/drops the truncated head; why_new=test_06 and prior drivemount tests send <4096 bytes of overlap ending with newline, leaving overlap_len>=_REDACT_OVERLAP_BYTES, discarding hit_prompt recovery, and EOF pending_head flush unexercised; seam=none; no_claim=real Google Colab CLI OAuth/Drive subprocesses (mocked subprocess.Popen with io.StringIO)
    def test_drivemount_reader_overlap_discard_prompt_recovery_and_eof_redaction(self):
        from unittest.mock import Mock, patch
        from h3ref import colab_runtime

        redacted_needle = "demo-marker-boundary-00001"
        near_prefix = redacted_needle[:-1]
        prompt_str = "Press Enter after you have granted access"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = colab_runtime.ColabRuntimeManager(
                root / "rt-dm",
                redactor=lambda s: s.replace(redacted_needle, "[REDACTED]"),
            )
            mgr.drive_auth_timeout = 2.0

            # 1. Line exceeds MAX_READER_LINE_BYTES (64) + _REDACT_OVERLAP_BYTES (4096) without newline,
            #    forcing discarding=True, then emits Drive auth prompt while discarding.
            pad = "A" * (64 - len(near_prefix))
            long_stream = pad + redacted_needle + ("B" * (colab_runtime._REDACT_OVERLAP_BYTES + 128)) + prompt_str
            st_slot = mgr._slot("primary")
            seen_awaiting = {"ok": False}
            polls = {"n": 0}

            def _fake_poll():
                polls["n"] += 1
                if st_slot.active_state == "awaiting_drive_auth":
                    seen_awaiting["ok"] = True
                    st_slot.drive_ack_event.set()
                    return 0
                return 0 if polls["n"] > 60 else None

            fake_proc = Mock()
            fake_proc.stdout = io.StringIO(long_stream)
            fake_proc.stdin = Mock()
            fake_proc.poll.side_effect = _fake_poll
            fake_proc.wait.return_value = 0
            fake_proc.returncode = 0

            with patch.object(colab_runtime, "MAX_READER_LINE_BYTES", 64), \
                 patch.object(colab_runtime.subprocess, "Popen", return_value=fake_proc):
                rc1, out1, timed_out1 = mgr._run_drivemount_once("colab", "oauth", "s-disc", {"H3_LANG": "en"})

            self.assertEqual(rc1, 0)
            self.assertFalse(timed_out1)
            self.assertTrue(seen_awaiting["ok"], "Drive auth prompt arriving during discarding=True must still be detected")
            self.assertNotIn(near_prefix, out1)
            self.assertNotIn(redacted_needle, out1)
            self.assertIn("[REDACTED]", out1)
            self.assertIn("[truncated]", out1)
            self.assertIn(prompt_str, out1)
            logs1 = "\n".join(st_slot.logs)
            self.assertNotIn(near_prefix, logs1)
            self.assertIn("[REDACTED]", logs1)

            # 2. Stream hits EOF without trailing newline while pending_head is collecting overlap bytes.
            st_slot.logs.clear()
            eof_stream = pad + redacted_needle + "EOF_TAIL"
            fake_eof = Mock()
            fake_eof.stdout = io.StringIO(eof_stream)
            fake_eof.stdin = Mock()
            fake_eof.poll.return_value = 0
            fake_eof.wait.return_value = 0
            fake_eof.returncode = 0

            with patch.object(colab_runtime, "MAX_READER_LINE_BYTES", 64), \
                 patch.object(colab_runtime.subprocess, "Popen", return_value=fake_eof):
                rc2, out2, timed_out2 = mgr._run_drivemount_once("colab", "oauth", "s-eof", {"H3_LANG": "en"})

            self.assertEqual(rc2, 0)
            self.assertFalse(timed_out2)
            self.assertNotIn(near_prefix, out2)
            self.assertNotIn(redacted_needle, out2)
            self.assertIn("[REDACTED]", out2)
            self.assertIn("[truncated]", out2)
            logs2 = "\n".join(st_slot.logs)
            self.assertNotIn(near_prefix, logs2)
            self.assertIn("[REDACTED]", logs2)

    # Value: protects=workbench/storyboard.py regenerate non-finite/overflow cny accumulation and strict demo-frames.json corruption/budget guards plus workbench/demo.py strict demo-frames.json guard; fails_when=regenerate writes NaN/Infinity into state.json or regenerate/demo.run silently overwrites corrupt demo-frames.json or exceeds SAFE_JSON_MAX_BYTES; why_new=test_08 only calls frame_records(strict=True) directly and test_10 only exercises frames.poll/GET snapshot, never storyboard.regenerate or demo.run; seam=none; no_claim=live APIMart generation (mocked frames.draw)
    def test_storyboard_regenerate_sanitizes_non_finite_cny_and_enforces_strict_demo_frames_budget(self):
        from unittest.mock import patch
        from PIL import Image
        from h3ref import control as h3_control
        from workbench.i18n import InputError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = _sample_film(root, shots=1)

            def _reject_non_finite(tok):
                raise ValueError(f"Non-standard JSON token emitted: {tok}")

            # 1. Live regenerate: overflow (1e308 + 1e308 -> inf -> 0.0) and NaN previous cny (NaN + 0.25 -> 0.25).
            for case_name, prev_cny, draw_cny, expected_cny in (
                ("overflow", 1e308, 1e308, 0.0),
                ("nan_prev", "NaN", 0.25, 0.25),
            ):
                with self.subTest(cny_case=case_name):
                    out = root / f"live-{case_name}"
                    (out / "inputs").mkdir(parents=True)
                    (out / "frames").mkdir(parents=True)
                    (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
                    (out / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
                    (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
                    pending = {
                        "key": "s1-1", "prompt": "clean frame prompt", "revision": f"rev-{case_name}",
                        "previous": {"cny": prev_cny}, "task": None, "applied": False,
                    }
                    (out / "inputs" / "frame-edit.json").write_text(json.dumps(pending), encoding="utf-8")
                    req = {
                        "kind": "film", "demo": False, "frames": "shot", "operation": "frame",
                        "output_dir": str(out), "lang": "en", "film": script,
                    }

                    def _fake_draw(_p, _refs, _aspect, target_path, **_kw):
                        Image.new("RGB", (32, 32), "#335577").save(target_path)
                        return draw_cny

                    with patch.object(frames, "draw", side_effect=_fake_draw):
                        storyboard.regenerate(req)

                    raw_state = (out / "state.json").read_text(encoding="utf-8")
                    parsed_state = json.loads(raw_state, parse_constant=_reject_non_finite)
                    self.assertEqual(parsed_state["frames"]["s1-1"]["cny"], expected_cny)

            # 2. Demo regenerate & demo.run refuse corrupt inputs/demo-frames.json without overwriting it.
            out_corrupt = root / "demo-corrupt-regen"
            (out_corrupt / "inputs").mkdir(parents=True)
            (out_corrupt / "frames").mkdir(parents=True)
            (out_corrupt / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_corrupt / "inputs" / "demo-film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_corrupt / "inputs" / "review.json").write_text(json.dumps({"dirty_segments": []}), encoding="utf-8")
            corrupt_path = out_corrupt / "inputs" / "demo-frames.json"
            corrupt_path.write_text("{corrupt-demo-json", encoding="utf-8")
            (out_corrupt / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "demo prompt", "revision": "rev-corrupt",
                "previous": {"cny": 0}, "task": None, "applied": False,
            }), encoding="utf-8")
            demo_req = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "frame",
                "output_dir": str(out_corrupt), "lang": "en", "film": script,
            }
            with self.assertRaises(OSError):
                storyboard.regenerate(demo_req)
            self.assertEqual(corrupt_path.read_text(encoding="utf-8"), "{corrupt-demo-json")

            with self.assertRaises(OSError):
                demo.run({**demo_req, "operation": "frames"})
            self.assertEqual(corrupt_path.read_text(encoding="utf-8"), "{corrupt-demo-json")

            # 3. Demo regenerate rejects oversized demo_payload before overwriting existing valid demo-frames.json.
            #    Keep demo-film.json, frame-edit.json, and existing demo-frames.json each under SAFE_JSON_MAX_BYTES (1024),
            #    while the merged demo_payload (s1-1 + existing s1-2) exceeds 1024 bytes.
            valid_demo_text = json.dumps({"frames": {"s1-2": {"prompt": "Y" * 700, "cny": 0}}})
            corrupt_path.write_text(valid_demo_text, encoding="utf-8")
            (out_corrupt / "inputs" / "frame-edit.json").write_text(json.dumps({
                "key": "s1-1", "prompt": "X" * 400, "revision": "rev-over",
                "previous": {"cny": 0}, "task": None, "applied": False,
            }), encoding="utf-8")
            with patch.object(h3_control, "SAFE_JSON_MAX_BYTES", 1024):
                with self.assertRaises(InputError) as cap_err:
                    storyboard.regenerate(demo_req)
            self.assertEqual(cap_err.exception.values.get("field"), "prompt")
            self.assertEqual(corrupt_path.read_text(encoding="utf-8"), valid_demo_text)

    # Value: protects=workbench/jobs.py Jobs.restart review.json rollback (both unlink-newly-created and restore-prior-text) plus prior_record restoration when request.json write fails; fails_when=a failed request.json write leaves behind a newly created or modified review.json or fails to restore prior_record on disk; why_new=test_03 fails both request.json and rollback save without mutating review.json, and test_restart_save_failure fails before review.json is written, leaving Jobs.restart lines 3635-3646 unexercised; seam=none; no_claim=filesystem power-loss atomicity across independent files
    def test_restart_rolls_back_review_json_and_record_when_request_write_fails(self):
        from unittest.mock import patch
        from workbench import jobs as jobs_mod
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            film_doc = _sample_film(root, shots=1)

            # Case A: No pre-existing review.json -> request.json write fails -> new review.json is unlinked and prior_record restored.
            storage_a = root / "wb-a"
            (storage_a / "jobs").mkdir(parents=True)
            out_a = root / "jobs" / "rev-new"
            (out_a / "inputs").mkdir(parents=True)
            (out_a / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_a / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            orig_req_a = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(out_a), "film": film_doc, "lang": "en",
            }
            (out_a / "inputs" / "request.json").write_text(json.dumps(orig_req_a), encoding="utf-8")
            rec_a_path = storage_a / "jobs" / "ra1.json"
            rec_a_path.write_text(json.dumps({
                "id": "ra1", "kind": "film", "status": "paused", "output_dir": str(out_a),
                "demo": True, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner_a = Jobs(ROOT, storage_a)
            self.addCleanup(runner_a.close)
            real_wj = jobs_mod.write_json
            wrote_review = {"seen": False}

            def _fail_req_only(path, value):
                if Path(path).name == "review.json":
                    wrote_review["seen"] = True
                if Path(path).name == "request.json":
                    raise OSError("ENOSPC on request.json")
                return real_wj(path, value)

            with patch.object(jobs_mod, "write_json", side_effect=_fail_req_only), \
                 patch.object(runner_a, "launch"):
                with self.assertRaises(OSError):
                    runner_a.restart(runner_a.find("ra1"), {**orig_req_a, "operation": "pipeline"}, {})

            self.assertTrue(wrote_review["seen"])
            self.assertFalse((out_a / "inputs" / "review.json").exists(), "Newly created review.json must be unlinked on rollback")
            disk_a = json.loads(rec_a_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_a["status"], "paused")
            self.assertEqual(disk_a["operation"], "frames")
            self.assertNotIn("restart_prev_operation", disk_a)
            self.assertFalse(runner_a.snapshot("ra1", include_logs=False).get("state_unreadable"))

            # Case B: Pre-existing review.json with custom formatting -> request.json write fails -> exact prior text restored.
            storage_b = root / "wb-b"
            (storage_b / "jobs").mkdir(parents=True)
            out_b = root / "jobs" / "rev-existing"
            (out_b / "inputs").mkdir(parents=True)
            (out_b / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_b / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            prior_rev_raw = '{"dirty_segments":[1],"confirmed_version":"prior-v1","custom_marker":"keep"}\n'
            rev_b_path = out_b / "inputs" / "review.json"
            rev_b_path.write_text(prior_rev_raw, encoding="utf-8")
            orig_req_b = {
                "kind": "film", "demo": True, "frames": "shot", "operation": "frames",
                "output_dir": str(out_b), "film": film_doc, "lang": "en",
            }
            (out_b / "inputs" / "request.json").write_text(json.dumps(orig_req_b), encoding="utf-8")
            rec_b_path = storage_b / "jobs" / "rb1.json"
            rec_b_path.write_text(json.dumps({
                "id": "rb1", "kind": "film", "status": "succeeded", "output_dir": str(out_b),
                "demo": True, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner_b = Jobs(ROOT, storage_b)
            self.addCleanup(runner_b.close)
            with patch.object(jobs_mod, "write_json", side_effect=_fail_req_only), \
                 patch.object(runner_b, "launch"):
                with self.assertRaises(OSError):
                    runner_b.restart(runner_b.find("rb1"), {**orig_req_b, "operation": "pipeline"}, {})

            self.assertEqual(rev_b_path.read_text(encoding="utf-8"), prior_rev_raw)
            disk_b = json.loads(rec_b_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_b["status"], "succeeded")
            self.assertEqual(disk_b["operation"], "frames")
            self.assertNotIn("restart_prev_operation", disk_b)
            self.assertFalse(runner_b.snapshot("rb1", include_logs=False).get("state_unreadable"))


class ShipPass1BlockingFixesRegressionsTest(unittest.TestCase):
    """Regressions for all 5 Pass 1 specialist + Red Team CRITICAL fixes."""

    # Value: protects=workbench/jobs.py Jobs._snapshot and Jobs.resume against stale _restore_operation='frame' when inputs/frame-edit.json already has applied=True; fails_when=_snapshot flips operation to 'frame' or reports can_resume_video=True on a blocked pipeline job, or resume() silently runs storyboard.regenerate() as an exit-0 no-op; why_new=test_02 only covered prepare_downgrade and _restore_drain_operation_if_needed, leaving _snapshot and resume untested with applied=True frame-edit.json; seam=none; no_claim=live external video provider calls (offline unit test)
    def test_01_snapshot_and_resume_ignore_stale_restore_operation_when_frame_edit_applied(self):
        from unittest.mock import patch
        from PIL import Image
        from workbench.i18n import InputError
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "stale-restore"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            script = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            Image.new("RGB", (32, 32), "#224466").save(out / "frames" / "s1-1.png")
            (out / "inputs" / "frame-edit.json").write_text(
                json.dumps({"key": "s1-1", "prompt": "p", "revision": "r1", "applied": True}),
                encoding="utf-8",
            )
            (out / "state.json").write_text(
                json.dumps({
                    "frames": {"s1-1": {"file": str(out / "frames" / "s1-1.png"), "prompt": "p", "cny": 0.1}},
                    "segs": {"0": {"submission_unknown": True, "provider": "runninghub"}},
                }),
                encoding="utf-8",
            )
            req = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "_restore_operation": "frame", "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": "v1", "dirty_segments": []}), encoding="utf-8"
            )
            (storage / "jobs" / "sr1.json").write_text(json.dumps({
                "id": "sr1", "kind": "film", "status": "paused", "output_dir": str(out),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner = Jobs(ROOT, storage)
            self.addCleanup(runner.close)
            init_snap = runner.snapshot("sr1", include_logs=False)
            (out / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": init_snap["review"]["version"], "dirty_segments": []}),
                encoding="utf-8",
            )
            snap = runner.snapshot("sr1", include_logs=False)
            self.assertTrue(snap["review"]["complete"])
            self.assertFalse(snap["can_resume_video"], "Applied frame-edit.json must not override blocked pipeline can_resume_video")
            with patch.object(runner, "launch") as launch_mock:
                with self.assertRaises(InputError):
                    runner.resume("sr1", {"APIMART_API_KEY": "am-test-0001", "RUNNINGHUB_API_KEY": "rh-test-0001"})
            launch_mock.assert_not_called()

            # Corrupt frame-edit.json alongside _restore_operation='frame' must also fail closed.
            (out / "inputs" / "frame-edit.json").write_text("{corrupt-json", encoding="utf-8")
            snap_bad = runner.snapshot("sr1", include_logs=False)
            self.assertTrue(snap_bad["state_unreadable"])
            with self.assertRaises(InputError):
                runner.resume("sr1", {"APIMART_API_KEY": "am-test-0001", "RUNNINGHUB_API_KEY": "rh-test-0001"})

    # Value: protects=h3ref/control.py atomic_write_text_safe against symlinked ancestor directories and mid-call POSIX parent symlink swap TOCTOU; fails_when=writing through a symlinked ancestor overwrites victim/inputs/<file> or swapping parent dir during os.open overwrites victim/<file>; why_new=prior atomic_write_text_safe tests only checked immediate symlink parent/leaf, never multi-level symlink ancestors or dir_fd parent swap TOCTOU; seam=none; no_claim=Windows kernel directory-rename races (POSIX dir_fd only)
    @unittest.skipIf(os.name == "nt", "POSIX ancestor symlink and dir_fd TOCTOU test")
    def test_02_atomic_write_text_safe_blocks_ancestor_symlink_and_parent_swap_toctou(self):
        from unittest.mock import patch
        from h3ref import control as h3_control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Symlinked ancestor directory (symlink_job -> victim_root where victim_root/inputs is a real subdir).
            victim_root = root / "victim-root"
            (victim_root / "inputs").mkdir(parents=True)
            victim_review = victim_root / "inputs" / "review.json"
            victim_review.write_text('{"victim": true}', encoding="utf-8")
            symlink_job = root / "symlink-job"
            os.symlink(victim_root, symlink_job)
            with self.assertRaises(OSError):
                h3_control.atomic_write_text_safe(symlink_job / "inputs" / "review.json", '{"pwned": true}')
            self.assertEqual(victim_review.read_text(encoding="utf-8"), '{"victim": true}')

            # 2. TOCTOU swap of job_dir/inputs -> victim_dir right when the temp file is opened.
            job_dir = root / "job-toctou"
            orig_inputs = job_dir / "inputs"
            orig_inputs.mkdir(parents=True)
            moved_inputs = root / "moved-inputs"
            victim_dir = root / "victim-dir"
            victim_dir.mkdir()
            victim_req = victim_dir / "request.json"
            victim_req.write_text('{"victim": true}', encoding="utf-8")

            real_open = os.open
            swapped = {"done": False}

            def _swap_on_tmp_open(path, *args, **kwargs):
                if not swapped["done"] and ".request.json." in str(path) and str(path).endswith(".tmp"):
                    swapped["done"] = True
                    orig_inputs.rename(moved_inputs)
                    os.symlink(victim_dir, orig_inputs)
                return real_open(path, *args, **kwargs)

            with patch.object(h3_control.os, "open", side_effect=_swap_on_tmp_open):
                h3_control.atomic_write_text_safe(orig_inputs / "request.json", '{"safe": true}')

            self.assertTrue(swapped["done"])
            self.assertEqual(victim_req.read_text(encoding="utf-8"), '{"victim": true}')
            self.assertEqual((moved_inputs / "request.json").read_text(encoding="utf-8"), '{"safe": true}')

    # Value: protects=h3ref/control.py open_safe_posix_worker_lock POSIX dir_fd pinning of inputs/ against mid-call symlink swap TOCTOU; fails_when=swapping job_dir/inputs -> victim_dir between validation and os.open creates or probes victim/worker.lock outside job_dir; why_new=prior worker lock tests only check static symlinks before call, leaving path-string os.open TOCTOU uncovered; seam=none; no_claim=Windows locking semantics (POSIX only)
    @unittest.skipIf(os.name == "nt", "POSIX dir_fd worker.lock TOCTOU test")
    def test_03_open_safe_posix_worker_lock_pins_inputs_dirfd_against_toctou_swap(self):
        from unittest.mock import patch
        from h3ref import control as h3_control

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_dir = root / "job-lock-toctou"
            orig_inputs = job_dir / "inputs"
            orig_inputs.mkdir(parents=True)
            moved_inputs = root / "moved-lock-inputs"
            victim_dir = root / "victim-lock-dir"
            victim_dir.mkdir()

            real_open = os.open
            swapped = {"done": False}

            def _swap_on_lock_open(path, *args, **kwargs):
                if not swapped["done"] and str(path).endswith("worker.lock"):
                    swapped["done"] = True
                    orig_inputs.rename(moved_inputs)
                    os.symlink(victim_dir, orig_inputs)
                return real_open(path, *args, **kwargs)

            with patch.object(h3_control.os, "open", side_effect=_swap_on_lock_open):
                fd = h3_control.open_safe_posix_worker_lock(job_dir, create=True)
                os.close(fd)

            self.assertTrue(swapped["done"])
            self.assertFalse((victim_dir / "worker.lock").exists(), "Victim directory must never receive worker.lock")
            self.assertTrue((moved_inputs / "worker.lock").exists(), "Original pinned inputs/ directory must receive worker.lock")

    # Value: protects=workbench/jobs.py Jobs._snapshot and Jobs.resume blocking when operation=='frames' has an errored submission_unknown frame and no remaining frames, plus assemble and empty-active_frame submission_unknown guards; fails_when=can_resume_video falls through to else and returns True, recovery_action returns resume_pipeline instead of jump_blocker, or resume() launches a no-op worker; why_new=no existing test covers a paused/stopped operation=='frames' job whose only missing frame has both submission_unknown=True and error set; seam=none; no_claim=live APIMart frame submission (offline unit test)
    def test_04_paused_frames_and_assemble_submission_unknown_block_resume(self):
        from unittest.mock import patch
        from PIL import Image
        from workbench.i18n import InputError
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "frames-unk"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            script = _sample_film(root, shots=2)
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            Image.new("RGB", (32, 32), "#224466").save(out / "frames" / "s1-1.png")
            (out / "state.json").write_text(
                json.dumps({
                    "frames": {
                        "s1-1": {"file": str(out / "frames" / "s1-1.png"), "prompt": "p1", "cny": 0.1},
                        "s1-2": {"submission_unknown": True, "error": "RuntimeError: read timed out", "prompt": "p2"},
                    },
                    "segs": {},
                }),
                encoding="utf-8",
            )
            req = {
                "kind": "film", "demo": False, "frames": "shot", "operation": "frames",
                "output_dir": str(out), "film": script, "lang": "en",
            }
            (out / "inputs" / "request.json").write_text(json.dumps(req), encoding="utf-8")
            (storage / "jobs" / "fu1.json").write_text(json.dumps({
                "id": "fu1", "kind": "film", "status": "paused", "output_dir": str(out),
                "demo": False, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner = Jobs(ROOT, storage)
            self.addCleanup(runner.close)
            snap = runner.snapshot("fu1", include_logs=False)
            self.assertFalse(snap["can_resume_frames"])
            self.assertFalse(snap["can_resume_video"])
            self.assertEqual(snap["recovery_action"], "jump_blocker")
            self.assertEqual(snap["blocking_target"], {"kind": "frame", "key_or_number": "s1-2"})
            with patch.object(runner, "launch") as launch_mock:
                with self.assertRaises(InputError):
                    runner.resume("fu1", {"APIMART_API_KEY": "am-test-0001"})
            launch_mock.assert_not_called()

            # Also verify operation=='assemble' with a submission_unknown segment blocks resume.
            out_asm = root / "jobs" / "asm-unk"
            (out_asm / "inputs").mkdir(parents=True)
            (out_asm / "frames").mkdir(parents=True)
            Image.new("RGB", (32, 32), "#224466").save(out_asm / "frames" / "s1-1.png")
            Image.new("RGB", (32, 32), "#224466").save(out_asm / "frames" / "s1-2.png")
            (out_asm / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out_asm / "inputs" / "review.json").write_text(json.dumps({"confirmed_version": "v1", "dirty_segments": []}), encoding="utf-8")
            (out_asm / "state.json").write_text(
                json.dumps({
                    "frames": {
                        "s1-1": {"file": str(out_asm / "frames" / "s1-1.png"), "prompt": "p1", "cny": 0.1},
                        "s1-2": {"file": str(out_asm / "frames" / "s1-2.png"), "prompt": "p2", "cny": 0.1},
                    },
                    "segs": {"0": {"submission_unknown": True, "provider": "runninghub"}},
                }),
                encoding="utf-8",
            )
            (out_asm / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "assemble",
                "output_dir": str(out_asm), "film": script, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "au1.json").write_text(json.dumps({
                "id": "au1", "kind": "film", "status": "paused", "output_dir": str(out_asm),
                "demo": False, "operation": "assemble", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")
            runner_asm = Jobs(ROOT, storage)
            self.addCleanup(runner_asm.close)
            init_asm = runner_asm.snapshot("au1", include_logs=False)
            (out_asm / "inputs" / "review.json").write_text(
                json.dumps({"confirmed_version": init_asm["review"]["version"], "dirty_segments": []}),
                encoding="utf-8",
            )
            snap_asm = runner_asm.snapshot("au1", include_logs=False)
            self.assertFalse(snap_asm["can_resume_video"])
            with self.assertRaises(InputError):
                runner_asm.resume("au1", {"APIMART_API_KEY": "am-test-0001", "RUNNINGHUB_API_KEY": "rh-test-0001"})

    # Value: protects=scripts/prepare_downgrade.py all-or-nothing atomicity (zero files mutated on read-only inputs/ or mid-loop lock contention while keeping O(1) peak worker.lock handles); fails_when=job_a is converted on disk before job_b fails lock acquisition and main() reports refusal without rollback; why_new=test_12 only checked O(1) FD peak on writable jobs and never tested lock failure on the second candidate; seam=none; no_claim=filesystem power loss mid-rollback (POSIX chmod/mock lock test)
    @unittest.skipIf(os.name == "nt", "POSIX worker.lock permission and mid-loop lock atomicity test")
    def test_05_prepare_downgrade_modifies_zero_files_when_second_job_lock_fails(self):
        from unittest.mock import patch
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out_a = root / "jobs" / "job-a"
            out_b = root / "jobs" / "job-b"
            (out_a / "inputs").mkdir(parents=True)
            (out_b / "inputs").mkdir(parents=True)
            (out_a / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_b / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec_a = storage / "jobs" / "01-job-a.json"
            rec_b = storage / "jobs" / "02-job-b.json"
            rec_a.write_text(json.dumps({
                "id": "01-job-a", "kind": "one", "demo": True, "status": "paused",
                "output_dir": str(out_a), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")
            rec_b.write_text(json.dumps({
                "id": "02-job-b", "kind": "film", "demo": True, "status": "paused",
                "output_dir": str(out_b), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")
            (out_b / "inputs" / "request.json").write_text('{"_restore_operation":"frame"}', encoding="utf-8")

            # Case 1: Restoring the second job's request requires writable inputs/.
            os.chmod(out_b / "inputs", 0o555)
            try:
                count, ids, blockers = pd.prepare_downgrade(storage, dry_run=False)
            finally:
                os.chmod(out_b / "inputs", 0o755)
            self.assertTrue(blockers)
            self.assertEqual(count, 0)
            self.assertEqual(ids, [])
            self.assertEqual(json.loads(rec_a.read_text(encoding="utf-8"))["status"], "paused")
            self.assertEqual(json.loads(rec_b.read_text(encoding="utf-8"))["status"], "paused")

            # Case 2: Concurrent worker takes lock on second job mid-write-loop -> earlier job_a rolled back cleanly.
            real_acq = pd._acquire_posix_worker_lock
            def _fail_write_lock_of_b(d):
                if Path(d).resolve() == out_b.resolve():
                    self.assertEqual(json.loads(rec_a.read_text(encoding="utf-8"))["status"], "interrupted")
                    raise BlockingIOError("locked mid-loop")
                return real_acq(d)

            with patch.object(pd, "_acquire_posix_worker_lock", side_effect=_fail_write_lock_of_b):
                count2, ids2, blockers2 = pd.prepare_downgrade(storage, dry_run=False)
            self.assertTrue(blockers2)
            self.assertEqual(count2, 0)
            self.assertEqual(ids2, [])
            self.assertEqual(json.loads(rec_a.read_text(encoding="utf-8"))["status"], "paused")
            self.assertEqual(json.loads(rec_b.read_text(encoding="utf-8"))["status"], "paused")


class ShipPass2BlockingFixesRegressionsTest(unittest.TestCase):
    """Regressions for all 5 Pass 2 specialist + Red Team CRITICAL fixes."""

    # Value: protects=scripts/prepare_downgrade.py fail-closed blocking when out_dir/inputs becomes unreadable/symlinked after Phase 1 scan; fails_when=preflight or write loop treats inputs_state=='unreadable' like 'missing' and skips POSIX worker.lock or mutates job record; why_new=prior tests only made inputs/ unreadable before Phase 1 scan, never between Phase 1 and Phase 2 preflight/write loop; seam=none; no_claim=Windows NTFS junction race (POSIX symlink test)
    @unittest.skipIf(os.name == "nt", "POSIX symlink swap test")
    def test_01_prepare_downgrade_blocks_inputs_symlink_swap_after_scan(self):
        from unittest.mock import patch
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "job-swap"
            (out / "inputs").mkdir(parents=True)
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            victim = root / "victim"
            victim.mkdir()
            rec = storage / "jobs" / "js1.json"
            rec.write_text(json.dumps({
                "id": "js1", "kind": "one", "demo": True, "status": "paused",
                "output_dir": str(out), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")

            real_probe = pd._probe_output_dir_state
            calls = {"inputs": 0}

            def _swap_inputs_on_preflight(path_obj):
                if Path(path_obj) == out / "inputs":
                    calls["inputs"] += 1
                    if calls["inputs"] == 2:
                        (out / "inputs").rename(root / "orig-inputs")
                        os.symlink(victim, out / "inputs")
                return real_probe(path_obj)

            with patch.object(pd, "_probe_output_dir_state", side_effect=_swap_inputs_on_preflight):
                cnt, ids, blockers = pd.prepare_downgrade(storage, dry_run=False)
            self.assertTrue(blockers)
            self.assertEqual((cnt, ids), (0, []))
            self.assertEqual(json.loads(rec.read_text(encoding="utf-8"))["status"], "paused")

    # Value: protects=scripts/prepare_downgrade.py safe backup reading with O_NOFOLLOW|O_NONBLOCK + S_ISREG + SAFE_JSON_MAX_BYTES before mutating files; fails_when=path.read_text or req_path.read_text follows a symlink swapped onto request.json after scan; why_new=no prior test swaps request.json to a symlink between Phase 1 scan and Phase 2 backup read; seam=none; no_claim=Windows reparse-point swap race (POSIX symlink test)
    @unittest.skipIf(os.name == "nt", "POSIX symlink backup-read test")
    def test_02_prepare_downgrade_backup_read_refuses_symlink_request_json(self):
        from unittest.mock import patch
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "job-bak"
            (out / "inputs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)
            (out / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            req_path = out / "inputs" / "request.json"
            req_path.write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            rec = storage / "jobs" / "jb1.json"
            rec.write_text(json.dumps({
                "id": "jb1", "kind": "film", "demo": True, "status": "paused",
                "output_dir": str(out), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")
            external = root / "external.txt"
            external.write_text("EXTERNAL_SECRET_DATA", encoding="utf-8")

            real_acq = pd._acquire_posix_worker_lock
            def _swap_req_on_write_lock(d):
                h = real_acq(d)
                req_path.unlink()
                os.symlink(external, req_path)
                return h

            with patch.object(pd, "_acquire_posix_worker_lock", side_effect=_swap_req_on_write_lock):
                count, ids, blockers = pd.prepare_downgrade(storage, dry_run=False)
            self.assertEqual((count, ids), (0, []))
            self.assertTrue(any("inputs/request.json is unsafe" in blocker for blocker in blockers))
            self.assertEqual(external.read_text(encoding="utf-8"), "EXTERNAL_SECRET_DATA")
            self.assertEqual(json.loads(rec.read_text(encoding="utf-8"))["status"], "paused")

    # Value: protects=scripts/prepare_downgrade.py preflight writability check when 0600 worker.lock already exists inside 0555 inputs/ and full rollback of prior jobs on write OSError plus clean main() error handling; fails_when=existing worker.lock lets preflight pass on read-only inputs/ leaving job_a mutated or main() crashes with uncaught PermissionError; why_new=test_05 had no pre-existing worker.lock in 0555 inputs/, missing the preflight bypass and write-loop rollback gap; seam=none; no_claim=kernel ENOSPC during rollback (POSIX chmod test)
    @unittest.skipIf(os.name == "nt", "POSIX chmod 0555 existing worker.lock test")
    def test_03_prepare_downgrade_readonly_inputs_with_existing_lock_leaves_zero_mutations(self):
        from scripts import prepare_downgrade as pd

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            film_doc = _sample_film(root, shots=1)

            out_a = root / "jobs" / "job-a"
            (out_a / "inputs").mkdir(parents=True)
            (out_a / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            rec_a = storage / "jobs" / "01-a.json"
            rec_a.write_text(json.dumps({
                "id": "01-a", "kind": "one", "demo": True, "status": "paused",
                "output_dir": str(out_a), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")

            out_b = root / "jobs" / "job-b"
            (out_b / "inputs").mkdir(parents=True)
            (out_b / "inputs" / "film.json").write_text(json.dumps(film_doc), encoding="utf-8")
            (out_b / "inputs" / "frame-edit.json").write_text(json.dumps({"key": "s1-1", "applied": False}), encoding="utf-8")
            (out_b / "state.json").write_text(json.dumps({"frames": {}, "segs": {}}), encoding="utf-8")
            (out_b / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": True, "frames": "shot", "operation": "pipeline",
                "drain_only": True, "_restore_operation": "frame",
                "output_dir": str(out_b), "film": film_doc, "lang": "en",
            }), encoding="utf-8")
            # Pre-existing 0600 worker.lock inside 0555 inputs/ directory.
            lock_b = out_b / "inputs" / "worker.lock"
            lock_b.write_text("", encoding="utf-8")
            os.chmod(lock_b, 0o600)
            rec_b = storage / "jobs" / "02-b.json"
            rec_b.write_text(json.dumps({
                "id": "02-b", "kind": "film", "demo": True, "status": "paused",
                "output_dir": str(out_b), "operation": "pipeline", "lang": "en",
                "has_unsettled_tasks": False, "state_unreadable": False,
            }), encoding="utf-8")

            os.chmod(out_b / "inputs", 0o555)
            try:
                cnt, ids, blockers = pd.prepare_downgrade(storage, dry_run=False)
                stderr_buf = io.StringIO()
                with mock.patch("sys.stderr", stderr_buf):
                    rc = pd.main(["--storage", str(storage)])
            finally:
                os.chmod(out_b / "inputs", 0o755)
            self.assertEqual(rc, 1)
            self.assertTrue(blockers)
            self.assertEqual((cnt, ids), (0, []))
            self.assertEqual(json.loads(rec_a.read_text(encoding="utf-8"))["status"], "paused")
            self.assertEqual(json.loads(rec_b.read_text(encoding="utf-8"))["status"], "paused")
            self.assertEqual(json.loads(rec_b.read_text(encoding="utf-8"))["operation"], "pipeline")

    # Value: protects=workbench/jobs.py Jobs._snapshot and Jobs.resume agreement on storyboard submission_unknown when operation=='pipeline' with incomplete review or operation in ('rewrite_prompts','rewrite_segment','segment') with can_resume_frames=True; fails_when=snapshot reports can_resume_video=True or recovery_action='resume_frames'/'resume_pipeline' while resume() rejects with InputError('resume'); why_new=test_04 only tested operation=='frames' and 'assemble', missing pipeline-incomplete-review and rewrite_prompts with can_resume_frames; seam=none; no_claim=live external APIMart/RunningHub calls (offline unit test)
    def test_04_pipeline_incomplete_review_and_rewrite_submission_unknown_snapshot_matches_resume(self):
        from PIL import Image
        from workbench.i18n import InputError
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            script = _sample_film(root, shots=2)

            # Case 1: operation='pipeline', review.complete=False, s1-1 submission_unknown=True (no error), s1-2 ungenerated.
            out1 = root / "jobs" / "pipe-unk-noerr"
            (out1 / "inputs").mkdir(parents=True)
            (out1 / "frames").mkdir(parents=True)
            (out1 / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out1 / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"submission_unknown": True, "prompt": "p1"}},
                "segs": {},
            }), encoding="utf-8")
            (out1 / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out1), "film": script, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "p1.json").write_text(json.dumps({
                "id": "p1", "kind": "film", "status": "paused", "output_dir": str(out1),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            # Case 2: operation='pipeline', review.complete=False, s1-1 submission_unknown=True + error, s1-2 done (can_resume_frames=False).
            out2 = root / "jobs" / "pipe-unk-err"
            (out2 / "inputs").mkdir(parents=True)
            (out2 / "frames").mkdir(parents=True)
            Image.new("RGB", (32, 32), "#224466").save(out2 / "frames" / "s1-2.png")
            (out2 / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out2 / "state.json").write_text(json.dumps({
                "frames": {
                    "s1-1": {"submission_unknown": True, "error": "read timeout", "prompt": "p1"},
                    "s1-2": {"file": str(out2 / "frames" / "s1-2.png"), "prompt": "p2", "cny": 0.1},
                },
                "segs": {},
            }), encoding="utf-8")
            (out2 / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "pipeline",
                "output_dir": str(out2), "film": script, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "p2.json").write_text(json.dumps({
                "id": "p2", "kind": "film", "status": "paused", "output_dir": str(out2),
                "demo": False, "operation": "pipeline", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            # Case 3: operation='rewrite_prompts', can_resume_frames=True, s1-1 submission_unknown=True.
            out3 = root / "jobs" / "rw-unk"
            (out3 / "inputs").mkdir(parents=True)
            (out3 / "frames").mkdir(parents=True)
            (out3 / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out3 / "state.json").write_text(json.dumps({
                "frames": {"s1-1": {"submission_unknown": True, "prompt": "p1"}},
                "segs": {},
            }), encoding="utf-8")
            (out3 / "inputs" / "request.json").write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "rewrite_prompts",
                "output_dir": str(out3), "film": script, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "p3.json").write_text(json.dumps({
                "id": "p3", "kind": "film", "status": "paused", "output_dir": str(out3),
                "demo": False, "operation": "rewrite_prompts", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner = Jobs(ROOT, storage)
            self.addCleanup(runner.close)
            for jid in ("p1", "p2", "p3"):
                with self.subTest(job_id=jid):
                    snap = runner.snapshot(jid, include_logs=False)
                    self.assertFalse(snap["can_resume_video"], f"{jid} must report can_resume_video=False")
                    self.assertEqual(snap["recovery_action"], "jump_blocker")
                    self.assertEqual(snap["blocking_target"], {"kind": "frame", "key_or_number": "s1-1"})
                    with self.assertRaises(InputError):
                        runner.resume(jid, {"APIMART_API_KEY": "am-test-0001", "RUNNINGHUB_API_KEY": "rh-test-0001"})

    # Value: protects=workbench/jobs.py Jobs.resume(intent='retrieve_only') preservation of _restore_operation='frame' and unsubmitted inputs/frame-edit.json draft across retrieve_only followed by normal resume; fails_when=retrieve_only skips _restore_operation promotion and strips _restore_operation from request.json so subsequent normal resume unlinks inputs/frame-edit.json; why_new=prior retrieve_only tests only started from operation=='frame', never from a settled job carrying _restore_operation=='frame' with operation=='frames'; seam=none; no_claim=live worker execution (launch mocked)
    def test_05_retrieve_only_preserves_restore_operation_and_frame_edit_draft(self):
        from unittest.mock import patch
        from PIL import Image
        from workbench.jobs import Jobs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "wb"
            (storage / "jobs").mkdir(parents=True)
            out = root / "jobs" / "draft-preserve"
            (out / "inputs").mkdir(parents=True)
            (out / "frames").mkdir(parents=True)
            script = _sample_film(root, shots=2)
            Image.new("RGB", (32, 32), "#224466").save(out / "frames" / "s1-1.png")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            fe_path = out / "inputs" / "frame-edit.json"
            fe_path.write_text(json.dumps({
                "key": "s1-1", "prompt": "user edited prompt draft", "revision": "rev-draft",
                "applied": False, "task": None,
            }), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({
                "frames": {
                    "s1-1": {"file": str(out / "frames" / "s1-1.png"), "prompt": "p1", "cny": 0.1},
                    "s1-2": {"task": "apimart-pending-2", "file": None, "error": None, "prompt": "p2"},
                },
                "segs": {},
            }), encoding="utf-8")
            req_path = out / "inputs" / "request.json"
            req_path.write_text(json.dumps({
                "kind": "film", "demo": False, "frames": "shot", "operation": "frames",
                "_restore_operation": "frame", "output_dir": str(out), "film": script, "lang": "en",
            }), encoding="utf-8")
            (storage / "jobs" / "dp1.json").write_text(json.dumps({
                "id": "dp1", "kind": "film", "status": "paused", "output_dir": str(out),
                "demo": False, "operation": "frames", "state_seeded": True, "lang": "en",
            }), encoding="utf-8")

            runner = Jobs(ROOT, storage)
            self.addCleanup(runner.close)
            env = {"APIMART_API_KEY": "am-test-0001"}
            with patch.object(runner, "launch"):
                runner.resume("dp1", env, intent="retrieve_only")
            saved_req = json.loads(req_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_req.get("_restore_operation"), "frame")
            self.assertTrue(fe_path.exists())
            # Simulate retrieve_only settling cleanly, then normal resume must preserve frame-edit.json and run op='frame'.
            runner.records["dp1"]["status"] = "paused"
            with patch.object(runner, "launch"):
                runner.resume("dp1", env)
            self.assertTrue(fe_path.exists(), "Subsequent normal resume must preserve unsubmitted frame-edit.json draft")
            final_req = json.loads(req_path.read_text(encoding="utf-8"))
            self.assertEqual(final_req.get("operation"), "frame")


class ShipPass3StateMachineFixesRegressionsTest(unittest.TestCase):
    def setUp(self):
        from contextlib import ExitStack
        from workbench.server import create_app

        contexts = ExitStack()
        self.addCleanup(contexts.close)
        self.root = Path(contexts.enter_context(tempfile.TemporaryDirectory()))
        env_path = self.root / ".env"
        env_path.write_text(
            "\n".join([
                "APIMART_API_KEY=test",
                "RUNNINGHUB_API_KEY=test",
                "VIDEO_PROVIDER=runninghub",
                "",
            ]),
            encoding="utf-8",
        )
        app = create_app(self.root / "storage", env_path)
        self.jobs = app.extensions["jobs"]
        self.addCleanup(self.jobs.close)
        self.client = app.test_client()
        self.headers = {"X-Workbench": "1", "Accept-Language": "en"}
        self.out = self.root / "film"
        self.job_url = "/api/jobs/film-job"
        self.request_path = self.out / "inputs" / "request.json"
        self.launch = contexts.enter_context(mock.patch.object(self.jobs, "launch"))
        contexts.enter_context(mock.patch("shutil.which", return_value="/fake/ffmpeg"))

    def _seed_paused_film(self, *, ready_frames=(), frame_records=None, segment_records=None,
                          shot_seconds=4.0, frame_edit=None):
        from PIL import Image

        (self.out / "inputs").mkdir(parents=True)
        (self.out / "frames").mkdir()
        script = _sample_film(self.root, shots=2)
        for index, shot in enumerate(script["shots"]):
            shot.update(start=index * shot_seconds, end=(index + 1) * shot_seconds)
        frame_records = dict(frame_records or {})
        for key in ready_frames:
            frame_path = self.out / "frames" / f"{key}.png"
            Image.new("RGB", (16, 16), "green").save(frame_path)
            frame_records[key] = {"file": str(frame_path), "cny": 0.1}
        operation = "frame" if frame_edit else "pipeline"
        request = {
            "kind": "film", "demo": False, "output_dir": str(self.out), "lang": "en",
            "frames": "shot", "operation": operation, "film": script,
        }
        (self.out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
        self.request_path.write_text(json.dumps(request), encoding="utf-8")
        (self.out / "state.json").write_text(json.dumps({
            "frames": frame_records, "segs": segment_records or {},
        }), encoding="utf-8")
        if frame_edit:
            (self.out / "inputs" / "frame-edit.json").write_text(json.dumps(frame_edit), encoding="utf-8")
        record = {
            "id": "film-job", "kind": "film", "demo": False, "output_dir": str(self.out),
            "status": "paused", "lang": "en", "operation": operation, "state_seeded": True,
        }
        self.jobs.records["film-job"] = record
        self.jobs.save(record)

    def _snapshot(self):
        response = self.client.get(self.job_url, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def _resume(self, **body):
        return self.client.post(f"{self.job_url}/resume", headers=self.headers, json=body)

    # Value: a failed edit in segment 2 must leave paid segment 1 retrievable even when segment 2 was never submitted.
    def test_failed_frame_edit_offers_retrieval_of_inflight_segment(self):
        self._seed_paused_film(
            ready_frames=("s1-1", "s2-1"), shot_seconds=10.0,
            segment_records={"0": {"task": "t-s1", "submitted": True, "provider": "runninghub"}},
        )
        review = {"confirmed_version": self._snapshot()["review"]["version"], "dirty_segments": []}
        (self.out / "inputs" / "review.json").write_text(json.dumps(review), encoding="utf-8")
        edit = self.client.post(f"{self.job_url}/frames/s2-1", headers=self.headers,
                                json={"prompt": "Edited frame prompt"})
        self.assertEqual(edit.status_code, 200, edit.get_data(as_text=True))
        request = json.loads(self.request_path.read_text(encoding="utf-8"))
        pending = json.loads((self.out / "inputs" / "frame-edit.json").read_text(encoding="utf-8"))
        storyboard.save_frame_failure(request, pending, "Policy rejected", "policy_rejected")
        record = self.jobs.find("film-job")
        record.update(status="failed", error="Policy rejected")
        self.jobs.save(record)
        self.launch.reset_mock()

        snapshot = self._snapshot()
        self.assertEqual(snapshot["operation"], "frame")
        self.assertIs(snapshot["can_resume_video"], False)
        self.assertEqual([card["task_pending"] for card in snapshot["segments"]], [True, False])
        self.assertEqual(snapshot["recovery_action"], "retrieve_only")
        response = self._resume(intent="retrieve_only")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.launch.assert_called_once()
        launched = self.launch.call_args.args[1]
        self.assertEqual(launched["operation"], "pipeline")
        self.assertIs(launched["drain_only"], True)
        self.assertIs(launched["drain_no_assemble"], True)

    # Value: an unknown video submission blocks normal resume while an existing storyboard task can still be retrieved.
    def test_inflight_frame_is_retrievable_with_unknown_segment(self):
        from workbench.i18n import InputError

        self._seed_paused_film(
            frame_records={"s1-1": {"task": "t-f1"}},
            segment_records={"0": {"submission_unknown": True}},
        )
        snapshot = self._snapshot()
        self.assertIs(snapshot["review"]["complete"], False)
        self.assertIs(snapshot["can_resume_frames"], True)
        self.assertIs(snapshot["can_resume_video"], False)
        self.assertEqual(snapshot["recovery_action"], "retrieve_only")
        with self.assertRaisesRegex(InputError, "^resume$"):
            self.jobs.resume("film-job", {})
        self.assertEqual(self._resume().status_code, 400)
        self.launch.assert_not_called()
        response = self._resume(intent="retrieve_only")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.launch.assert_called_once()
        launched = self.launch.call_args.args[1]
        self.assertEqual(launched["operation"], "frames")
        self.assertIs(launched["drain_only"], True)

    # Value: a sibling unknown frame must not hide paid segment retrieval when the active edit is an unsubmitted draft.
    def test_sibling_unknown_frame_does_not_hide_segment_retrieval(self):
        draft = {"key": "s1-1", "prompt": "Unsubmitted draft", "revision": "rev-draft", "applied": False}
        self._seed_paused_film(
            ready_frames=("s1-1",), frame_records={"s1-2": {"submission_unknown": True}},
            segment_records={"0": {"task": "t-s1", "submitted": True, "provider": "runninghub"}},
            frame_edit=draft,
        )
        snapshot = self._snapshot()
        self.assertEqual(snapshot["blocking_target"], {"kind": "frame", "key_or_number": "s1-2"})
        self.assertEqual(snapshot["recovery_action"], "retrieve_only")
        response = self._resume(intent="retrieve_only")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.launch.assert_called_once()
        launched = self.launch.call_args.args[1]
        self.assertEqual(launched["operation"], "pipeline")
        self.assertIs(launched["drain_only"], True)
        self.assertEqual(launched["_restore_operation"], "frame")
        self.assertEqual(json.loads((self.out / "inputs" / "frame-edit.json").read_text(encoding="utf-8")), draft)

    # Value: a stale terminal segment failure must not block resuming missing storyboard frames before review.
    def test_stale_terminal_segment_allows_resuming_missing_frames(self):
        self._seed_paused_film(ready_frames=("s1-2",), segment_records={"0": {"terminal_failed": True}})
        snapshot = self._snapshot()
        self.assertIs(snapshot["review"]["complete"], False)
        self.assertIs(snapshot["can_resume_frames"], True)
        self.assertIs(snapshot["can_resume_video"], True)
        self.assertEqual(snapshot["recovery_action"], "resume_frames")
        response = self._resume()
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[1]["operation"], "frames")

    # Value: pipeline-to-frames downgrade must reject an unknown segment submission even when every frame is ready.
    def test_unknown_segment_blocks_pipeline_resume_before_review(self):
        from workbench.i18n import InputError

        self._seed_paused_film(
            ready_frames=("s1-1", "s1-2"), segment_records={"0": {"submission_unknown": True}},
        )
        snapshot = self._snapshot()
        self.assertIs(snapshot["review"]["ready"], True)
        self.assertIs(snapshot["review"]["complete"], False)
        self.assertIs(snapshot["can_resume_video"], False)
        self.assertEqual(snapshot["blocking_target"], {"kind": "segment", "key_or_number": 1})
        with self.assertRaisesRegex(InputError, "^resume$"):
            self.jobs.resume("film-job", {})
        self.assertEqual(self._resume().status_code, 400)
        self.launch.assert_not_called()


class ShipPass3Batch2SecurityDowngradeRegressionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.storage = self.root / "storage"
        (self.storage / "jobs").mkdir(parents=True)

    def _paused_job(self, jid, *, kind="film", restore=False):
        out = self.root / jid
        (out / "inputs").mkdir(parents=True)
        record_path = self.storage / "jobs" / f"{jid}.json"
        record = {
            "id": jid, "kind": kind, "status": "paused", "operation": "pipeline",
            "demo": False, "output_dir": str(out), "lang": "en",
            "has_unsettled_tasks": False, "state_unreadable": False,
        }
        record_path.write_text(json.dumps(record), encoding="utf-8")
        (out / "state.json").write_text("{}", encoding="utf-8")
        if restore:
            (out / "inputs" / "request.json").write_text(
                '{"operation":"pipeline","_restore_operation":"frame","drain_only":true}',
                encoding="utf-8",
            )
            (out / "inputs" / "frame-edit.json").write_text('{"applied":false}', encoding="utf-8")
        return out, record_path

    # Value: node warnings preserve the classifier's newline boundary and existing priority.
    def test_node_warning_classification(self):
        from h3ref.control import LogAlertTracker

        tracker = LogAlertTracker()
        for line, expected in (
            ("隔离中的节点已恢复", "info"),
            ("节点已隔离", "warn"),
            ("正在检查节点\n服务不可用", "info"),
            ("节点\r服务不可用", "warn"),
            ("ERROR: 节点不可用", "error"),
        ):
            with self.subTest(line=line):
                self.assertEqual(tracker.feed_line(line), expected)
        long_node_line = "节点" * 8000
        start = time.monotonic()
        self.assertEqual(tracker.feed_line(long_node_line), "info")
        self.assertLess(time.monotonic() - start, 0.1)

    # Value: prefill reports a type error for non-string prompts through both entry points.
    def test_prefill_requires_a_string_prompt(self):
        from workbench.i18n import InputError
        from workbench.references import project_prefill
        from workbench.server import create_app

        out, _ = self._paused_job("clip", kind="one")
        request_path = out / "inputs" / "request.json"
        app = create_app(self.storage, self.root / ".env")
        self.addCleanup(app.extensions["jobs"].close)
        client = app.test_client()
        for prompt in (42, {"local_path": "/private/secret/file.png"}, [], False):
            saved = {"kind": "one", "prompt": prompt}
            with self.subTest(prompt_type=type(prompt).__name__, entry="project"):
                with self.assertRaisesRegex(InputError, "^job_prefill_corrupt$"):
                    project_prefill(saved)
            with self.subTest(prompt_type=type(prompt).__name__, entry="http"):
                request_path.write_text(json.dumps(saved), encoding="utf-8")
                response = client.get("/api/jobs/clip/prefill")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["code"], "job_prefill_corrupt")
                self.assertNotIn("/private/secret/file.png", response.get_data(as_text=True))
        depth = 1500
        request_path.write_text('{"kind":"one","prompt":' + ("[" * depth) + ("]" * depth) + "}", encoding="utf-8")
        deep_resp = client.get("/api/jobs/clip/prefill")
        self.assertEqual(deep_resp.status_code, 400)
        self.assertEqual(deep_resp.get_json()["code"], "job_prefill_corrupt")
        self.assertEqual(project_prefill({"kind": "one", "prompt": None})["prompt"], "")
        self.assertEqual(project_prefill({"kind": "one"})["prompt"], "")

    # Value: dry-run on empty storage leaves existing directory entries untouched.
    def test_dry_run_does_not_create_server_lock(self):
        from scripts import prepare_downgrade as pd
        from workbench.instance import single_instance

        missing = self.root / "missing"
        self.assertEqual(pd.prepare_downgrade(self.storage, dry_run=True), (0, [], []))
        self.assertFalse((self.storage / "server.lock").exists())
        self.assertEqual(pd.prepare_downgrade(missing, dry_run=True), (0, [], []))
        self.assertFalse(missing.exists())
        with single_instance(self.storage):
            with self.assertRaises(SystemExit):
                pd.prepare_downgrade(self.storage, dry_run=True)

    # Value: an invalid lock file type refuses before any conversion in dry-run or write mode.
    def test_server_lock_requires_regular_file(self):
        from scripts import prepare_downgrade as pd
        from workbench.instance import single_instance

        _, record_path = self._paused_job("a")
        lock_path = self.storage / "server.lock"
        lock_path.mkdir()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                count, ids, blockers = pd.prepare_downgrade(self.storage, dry_run=dry_run)
                self.assertEqual((count, ids), (0, []))
                self.assertTrue(any("server.lock" in blocker for blocker in blockers))
        with self.assertRaises(OSError):
            with single_instance(self.storage):
                self.fail("accepted a directory as server.lock")
        self.assertEqual(json.loads(record_path.read_text(encoding="utf-8"))["status"], "paused")
        if os.name != "nt":
            lock_path.rmdir()
            outside = self.root / "outside-target.lock"
            os.symlink(outside, lock_path)
            for dry_run in (True, False):
                with self.subTest(symlink_dry_run=dry_run):
                    count, ids, blockers = pd.prepare_downgrade(self.storage, dry_run=dry_run)
                    self.assertEqual((count, ids), (0, []))
                    self.assertTrue(blockers)
                    self.assertFalse(outside.exists())
            with self.assertRaises(OSError):
                with single_instance(self.storage):
                    self.fail("accepted a symlink as server.lock")
            self.assertFalse(outside.exists())

    # Value: a preflight refusal leaves earlier candidates' input directories alone.
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "requires POSIX mode permissions")
    def test_preflight_does_not_create_worker_locks(self):
        from scripts import prepare_downgrade as pd

        first, _ = self._paused_job("a")
        second, _ = self._paused_job("b", restore=True)
        (second / "inputs" / "worker.lock").touch()
        (second / "inputs").chmod(0o555)
        self.addCleanup((second / "inputs").chmod, 0o755)
        count, ids, blockers = pd.prepare_downgrade(self.storage)
        self.assertEqual((count, ids), (0, []))
        self.assertTrue(blockers)
        self.assertFalse((first / "inputs" / "worker.lock").exists())

    # Value: converting only the metadata works when historical inputs are read-only.
    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "requires POSIX mode permissions")
    def test_record_only_conversion_accepts_readonly_inputs_without_worker_lock(self):
        from scripts import prepare_downgrade as pd

        out, record = self._paused_job("a")
        (out / "inputs").chmod(0o555)
        self.addCleanup((out / "inputs").chmod, 0o755)
        self.assertEqual(pd.prepare_downgrade(self.storage), (1, ["a"], []))
        self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["status"], "interrupted")
        self.assertFalse((out / "inputs" / "worker.lock").exists())

    # Value: a worker change after the scan aborts conversion and restores earlier records.
    @unittest.skipIf(os.name == "nt", "requires POSIX worker lock")
    def test_locked_candidate_rechecks_pending_frames_and_request(self):
        from scripts import prepare_downgrade as pd

        acquire = pd._acquire_posix_worker_lock
        for change in ("frame", "request"):
            with self.subTest(change=change):
                self.storage = self.root / f"{change}-storage"
                (self.storage / "jobs").mkdir(parents=True)
                _, record_a = self._paused_job(f"{change}-a")
                second, record_b = self._paused_job(f"{change}-b", restore=True)

                def acquire_after_change(out):
                    if out == second and json.loads(record_a.read_text(encoding="utf-8"))["status"] == "interrupted":
                        if change == "frame":
                            (out / "state.json").write_text('{"frames":{"s1-1":{"task":"paid-frame"}}}', encoding="utf-8")
                        else:
                            (out / "inputs" / "request.json").write_text('{"operation":"pipeline"}', encoding="utf-8")
                    return acquire(out)

                with mock.patch.object(pd, "_acquire_posix_worker_lock", side_effect=acquire_after_change):
                    count, ids, blockers = pd.prepare_downgrade(self.storage)
                self.assertEqual((count, ids), (0, []))
                self.assertTrue(blockers)
                for path in (record_a, record_b):
                    self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], "paused")

    # Value: a request write failing after both record writes restores both records and surfaces the CLI error.
    def test_mid_write_oserror_restores_jobs_and_returns_cli_error(self):
        from contextlib import redirect_stderr
        from scripts import prepare_downgrade as pd

        _, record_a = self._paused_job("a")
        out, record_b = self._paused_job("b", restore=True)
        request_path = out / "inputs" / "request.json"
        original = {path: path.read_bytes() for path in (record_a, record_b, request_path)}
        write_json = pd.write_json

        def fail_request(path, value):
            if path == request_path:
                for record in (record_a, record_b):
                    self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["status"], "interrupted")
                raise OSError("request write failed")
            write_json(path, value)

        with mock.patch.object(pd, "write_json", side_effect=fail_request):
            with self.assertRaisesRegex(OSError, "request write failed"):
                pd.prepare_downgrade(self.storage)
            self.assertEqual({path: path.read_bytes() for path in original}, original)
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(pd.main(["--storage", str(self.storage)]), 1)
            self.assertIn("request write failed", stderr.getvalue())
            self.assertEqual({path: path.read_bytes() for path in original}, original)

        atomic_write = pd.control.atomic_write_text_safe

        def fail_rollback(path, value):
            if path == record_a and json.loads(value)["status"] == "paused":
                raise OSError("record restore failed")
            atomic_write(path, value)

        with mock.patch.object(pd, "write_json", side_effect=fail_request), \
             mock.patch.object(pd.control, "atomic_write_text_safe", side_effect=fail_rollback), \
             redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(pd.main(["--storage", str(self.storage)]), 1)
        self.assertIn("rollback incomplete for job(s): a", stderr.getvalue())

    # Value: an unavailable ComfyUI cannot prevent RunningHub retrieval, while a pure ComfyUI drain still waits.
    def test_mixed_provider_retrieval_launches_with_comfy_offline(self):
        from h3ref import colab_runtime
        from workbench.server import create_app

        env_file = self.root / ".env"
        env_file.write_text(
            "VIDEO_PROVIDER=runninghub\nRUNNINGHUB_API_KEY=test-rh\n"
            "COMFYUI_URL=http://127.0.0.1:8188\nAPIMART_API_KEY=test-am\n",
            encoding="utf-8",
        )
        script = _sample_film(self.root, shots=2)
        for index, shot in enumerate(script["shots"]):
            shot.update(start=index * 10, end=(index + 1) * 10)
        comfy_rec = {"task": "comfy-task", "provider": "comfyui", "comfyui_url": "http://127.0.0.1:8188"}
        for jid, segs, frame_records in (
            ("pure", {"0": comfy_rec}, {}),
            ("mixed", {"0": {"task": "rh-task", "provider": "runninghub"}, "1": comfy_rec}, {}),
            ("frames", {"1": comfy_rec}, {"s1-1": {"task": "frame-task"}}),
        ):
            out, _ = self._paused_job(jid)
            request = {"kind": "film", "demo": False, "operation": "pipeline", "frames": "shot" if frame_records else "none",
                       "output_dir": str(out), "film": script, "lang": "en"}
            (out / "inputs" / "request.json").write_text(json.dumps(request), encoding="utf-8")
            (out / "inputs" / "film.json").write_text(json.dumps(script), encoding="utf-8")
            (out / "state.json").write_text(json.dumps({"segs": segs, "frames": frame_records}), encoding="utf-8")
        app = create_app(self.storage, env_file)
        jobs = app.extensions["jobs"]
        self.addCleanup(jobs.close)
        client = app.test_client()
        headers = {"X-Workbench": "1", "Accept-Language": "en"}
        with mock.patch("shutil.which", return_value="/fake/ffmpeg"), \
             mock.patch.object(colab_runtime, "probe_comfyui", return_value={"online": False}) as probe, \
             mock.patch.object(jobs, "launch") as launch:
            pure = client.post("/api/jobs/pure/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(pure.status_code, 400, pure.get_json())
            self.assertEqual(pure.get_json()["code"], "comfy_offline")
            launch.assert_not_called()
            mixed = client.post("/api/jobs/mixed/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(mixed.status_code, 200, mixed.get_json())
            launch.assert_called_once()
            mixed_request = launch.call_args.args[1]
            self.assertTrue(mixed_request["drain_only"])
            jobs.records["mixed"]["status"] = "paused"
            launch.reset_mock()
            with mock.patch.object(app.extensions["colab_runtime"], "stopping_urls",
                                   return_value={"http://127.0.0.1:8188"}):
                frames_reply = client.post("/api/jobs/frames/resume", json={"intent": "retrieve_only"}, headers=headers)
            self.assertEqual(frames_reply.status_code, 200, frames_reply.get_json())
            launch.assert_called_once()
            self.assertEqual(probe.call_count, 2)  # A stopping node is skipped entirely.

        with mock.patch.dict(os.environ, {"VIDEO_PROVIDER": "runninghub", "COMFYUI_URL": "http://127.0.0.1:8188"}), \
             mock.patch.object(comfy, "poll", side_effect=ConnectionError("offline")), \
             mock.patch.object(rh, "poll", return_value={"state": "done", "url": "stub", "cny": 1.25}), \
             mock.patch.object(http, "download", side_effect=lambda url, path: path.write_bytes(b"clip")), \
             mock.patch.object(media, "last_frame", side_effect=lambda clip, path: path.write_bytes(b"tail")):
            with self.assertRaisesRegex(ConnectionError, "offline"):
                storyboard.run(mixed_request)
        mixed_out = Path(mixed_request["output_dir"])
        segments_after = json.loads((mixed_out / "state.json").read_text(encoding="utf-8"))["segs"]
        self.assertEqual((mixed_out / "clips" / "seg1.mp4").read_bytes(), b"clip")
        self.assertEqual(segments_after["0"]["cny"], 1.25)
        self.assertEqual(segments_after["1"]["task"], "comfy-task")
        self.assertFalse(segments_after["1"].get("terminal_failed"))


class ShipPass3Batch3IoOrphanGraceLogRegressionsTest(unittest.TestCase):
    def setUp(self):
        from workbench.server import create_app

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.storage = self.root / "storage"
        app = create_app(self.storage, self.root / ".env")
        self.jobs = app.extensions["jobs"]
        self.addCleanup(self.jobs.close)
        self.client = app.test_client()
        self.headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": "en"}

    def _film_job(self, identifier, *, with_clip=False):
        from PIL import Image
        from workbench.jobs import write_json

        out = self.root / identifier
        (out / "inputs").mkdir(parents=True)
        (out / "frames").mkdir()
        script = _sample_film(self.root, shots=1 if with_clip else 2)
        frame_records = {}
        for index, shot in enumerate(script["shots"]):
            shot.update(start=index * 10.0, end=(index + 1) * 10.0)
            key = f"s{index + 1}-1"
            path = out / "frames" / f"{key}.png"
            Image.new("RGB", (16, 16), "green").save(path)
            frame_records[key] = {"file": str(path), "cny": 0}
        state = {"frames": frame_records, "segs": {"0": {"zh": "old source", "h3": "old H3"}}}
        if with_clip:
            clip = out / "clips" / "seg1.mp4"
            clip.parent.mkdir()
            clip.write_bytes(b"clip")
            state["segs"]["0"].update(file=str(clip), cny=0)
        operation = "pipeline" if with_clip else "frames"
        request = {"kind": "film", "demo": False, "output_dir": str(out), "lang": "en",
                   "frames": "shot", "operation": operation, "film": script}
        write_json(out / "state.json", state)
        write_json(out / "inputs" / "film.json", script)
        write_json(out / "inputs" / "request.json", request)
        record = {"id": identifier, "kind": "film", "demo": False, "output_dir": str(out),
                  "status": "paused", "lang": "en", "operation": operation, "state_seeded": True}
        self.jobs.records[identifier] = record
        self.jobs.save(record)
        snapshot = self.jobs.snapshot(identifier, include_logs=False)
        write_json(out / "inputs" / "review.json", {
            "confirmed_version": snapshot["review"]["version"], "dirty_segments": [],
        })
        snapshot = self.jobs.snapshot(identifier, include_logs=False)
        self.assertTrue(snapshot["review"]["complete"])
        return out, request, snapshot

    # Value: binary companion bytes survive a failed restart, and both video routes can still queue.
    def test_video_routes_snapshot_non_utf8_assembly_edit(self):
        from workbench import jobs as jobs_mod

        binary_edit = b"\xff\xfe\x00bad"
        for suffix in ("assemble", "segments/1/regenerate"):
            with self.subTest(route=suffix):
                identifier = suffix.split("/")[0]
                out, _, snapshot = self._film_job(identifier, with_clip=True)
                edit_path = out / "inputs" / "assembly-edit.json"
                edit_path.write_bytes(binary_edit)
                version = snapshot["assembly"]["version"] if suffix == "assemble" else snapshot["segments"][0]["version"]
                url = f"/api/jobs/{identifier}/{suffix}"
                with mock.patch.object(jobs_mod, "preflight"), mock.patch.object(self.jobs, "launch"), \
                     mock.patch.object(self.jobs, "before_video_launch", None):
                    with mock.patch.object(self.jobs, "save", side_effect=OSError("restart record write failed")) as save:
                        failed = self.client.post(url, headers=self.headers, json={"version": version})
                    self.assertEqual(failed.status_code, 500, failed.get_data(as_text=True))
                    save.assert_called_once()
                    self.assertEqual(edit_path.read_bytes(), binary_edit)
                    accepted = self.client.post(url, headers=self.headers, json={"version": version})
                self.assertEqual(accepted.status_code, 200, accepted.get_data(as_text=True))
                self.jobs.find(identifier)["status"] = "paused"

    # Value: a non-regular companion is skipped entirely, even if its path later becomes a regular file.
    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFO")
    def test_companion_snapshot_does_not_treat_fifo_as_missing(self):
        out = self.root / "fifo-job"
        (out / "inputs").mkdir(parents=True)
        edit = out / "inputs" / "frame-edit.json"
        os.mkfifo(edit)
        with self.jobs.lock, self.assertRaisesRegex(OSError, "restart failed"):
            with self.jobs._rollback_companion_files(out, {"id": "fifo-job"}, (edit.name,), include_state=False):
                edit.unlink()
                edit.write_bytes(b"replacement")
                raise OSError("restart failed")
        self.assertTrue(edit.is_file(), "a skipped FIFO snapshot must not delete the replacement")
        self.assertEqual(edit.read_bytes(), b"replacement")
        secret = self.root / "external-secret.txt"
        secret.write_bytes(b"TOP_SECRET_OUTSIDE_DATA")
        edit.unlink()
        os.symlink(secret, edit)
        with self.jobs.lock, self.assertRaisesRegex(OSError, "restart failed"):
            with self.jobs._rollback_companion_files(out, {"id": "fifo-job"}, (edit.name,), include_state=False):
                edit.unlink()
                edit.write_bytes(b"local-only")
                raise OSError("restart failed")
        self.assertEqual(edit.read_bytes(), b"local-only")
        self.assertNotIn(b"TOP_SECRET_OUTSIDE_DATA", edit.read_bytes())

    # Value: a failed continue preserves state and both prompt formats, and removes a newly written prompt.
    def test_continue_rolls_back_reconciled_prompt_files(self):
        from workbench import jobs as jobs_mod

        out, _, _ = self._film_job("prompts")
        prompts = out / "prompts"
        prompts.mkdir()
        zh = prompts / "seg1.zh.txt"
        h3 = prompts / "seg1.h3.txt"
        created = prompts / "seg2.zh.txt"
        zh.write_bytes(b"old source\r\n")
        h3.write_bytes(b"old H3\r\n")
        state = out / "state.json"
        prior_state = state.read_bytes()
        jobs_mod.write_json(out / "inputs" / "prompt-rewrite.json", {
            "mode": "single", "revision": "pending", "applied": False,
            "targets": [{"number": 1, "prompt": "new source"}, {"number": 2, "prompt": "new second source"}],
        })

        def fail_save(_record):
            self.assertNotEqual(state.read_bytes(), prior_state)
            self.assertEqual(zh.read_bytes(), b"new source")
            self.assertFalse(h3.exists())
            self.assertEqual(created.read_bytes(), b"new second source")
            raise OSError("restart record write failed")

        with mock.patch.object(jobs_mod, "preflight"), mock.patch.object(self.jobs, "before_video_launch", None), \
             mock.patch.object(self.jobs, "save", side_effect=fail_save):
            with self.assertRaisesRegex(OSError, "restart record write failed"):
                self.jobs.continue_film("prompts", {})
        self.assertEqual(state.read_bytes(), prior_state)
        self.assertEqual(set(prompts.iterdir()), {zh, h3})
        self.assertEqual(zh.read_bytes(), b"old source\r\n")
        self.assertEqual(h3.read_bytes(), b"old H3\r\n")

    # Value: a failed request write removes state seeded during restart when no prior state existed.
    def test_restart_unlinks_newly_seeded_state(self):
        from workbench import jobs as jobs_mod

        out, request, _ = self._film_job("no-state")
        state = out / "state.json"
        state.unlink()
        write_json = jobs_mod.write_json

        def fail_request(path, value):
            if path.name == "request.json":
                self.assertTrue(state.is_file())
                raise OSError("request write failed")
            return write_json(path, value)

        with mock.patch.object(jobs_mod, "write_json", side_effect=fail_request):
            with self.assertRaisesRegex(OSError, "request write failed"):
                self.jobs.restart(self.jobs.find("no-state"), request, {})
        self.assertFalse(state.exists())

    # Value: a held lock with another owner or operation cannot authorize signaling a recycled process group.
    @unittest.skipIf(os.name == "nt", "POSIX process groups only")
    def test_reused_orphan_group_refuses_unrelated_lock_metadata(self):
        from workbench import jobs as jobs_mod

        import fcntl

        inputs = self.root / "inputs"
        inputs.mkdir()
        pid = 99999
        for meta in ({"source": "cli", "pgid": pid}, {"source": "workbench", "pgid": pid, "operation_id": "other"}):
            with self.subTest(meta=meta), (inputs / "worker.lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                json.dump(meta, lock)
                lock.flush()
                with mock.patch.object(jobs_mod, "_pid_reused", return_value=False), \
                     mock.patch.object(jobs_mod, "process_alive", return_value=False), \
                     mock.patch.object(jobs_mod, "_posix_group_alive", return_value=True), \
                     mock.patch.object(os, "killpg", side_effect=AssertionError("unverified group signaled")) as killpg, \
                     mock.patch.object(os, "kill") as kill:
                    expected_operation = {"expected_operation_id": "expected"} if meta["source"] == "workbench" else {}
                    with self.assertRaises(PermissionError):
                        jobs_mod._terminate_verified_orphan(pid, "old", self.root, **expected_operation)
                    killpg.assert_not_called()
                    kill.assert_not_called()

    # Value: a live descendant can prove it owns the actual lock inode after its session leader exits.
    @unittest.skipUnless(sys.platform == "darwin" or sys.platform.startswith("linux"), "requires process FD inspection")
    def test_live_orphan_group_keeps_lock_inode(self):
        import signal
        from h3ref import control
        from workbench import jobs as jobs_mod

        script = """
import fcntl, json, os, subprocess, sys
fd = int(sys.argv[1])
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
pid = os.getpid()
os.write(fd, json.dumps({"source": "workbench", "operation_id": "live", "pid": pid, "pgid": pid}).encode())
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], pass_fds=(fd,))
"""
        fd = control.open_safe_posix_worker_lock(self.root, create=True)
        try:
            leader = subprocess.Popen([sys.executable, "-c", script, str(fd)], start_new_session=True, pass_fds=(fd,))
        finally:
            os.close(fd)
        try:
            self.assertEqual(leader.wait(timeout=5), 0)
            self.assertFalse(jobs_mod.process_alive(leader.pid))
            self.assertTrue(jobs_mod._verify_posix_lock_group_ownership(self.root, leader.pid, "live"))
            self.assertFalse(jobs_mod._verify_posix_lock_group_ownership(self.root, os.getpgrp(), "live"))
            self.assertFalse(jobs_mod._verify_posix_lock_group_ownership(self.root, leader.pid, "other"))
            jobs_mod._terminate_verified_orphan(leader.pid, None, self.root, expected_operation_id="live")
            self.assertEqual(jobs_mod.probe_worker_lock(self.root), "unlocked")
        finally:
            if jobs_mod._posix_group_alive(leader.pid):
                try:
                    os.killpg(leader.pid, signal.SIGKILL)
                except ProcessLookupError:
                    self.assertIsNotNone(leader.poll())
            leader.wait(timeout=5)

    # Value: default grace outlasts an old 2.5s deadline and releases the worker as soon as the submission settles.
    def test_submission_grace_waits_for_four_second_task_id(self):
        from workbench import jobs as jobs_mod

        now = 0.0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def unsettled(_out, _kind):
            return ([{"state": "submission_unknown"}] if now < 4.0 else [{"state": "task_pending", "task": "landed"}]), False

        with mock.patch.dict(os.environ, {"H3_STOP_SUBMISSION_GRACE_SECONDS": ""}), \
             mock.patch.object(jobs_mod.time, "monotonic", side_effect=lambda: now), \
             mock.patch.object(jobs_mod.time, "sleep", side_effect=sleep), \
             mock.patch.object(jobs_mod, "unsettled_tasks", side_effect=unsettled), \
             mock.patch.object(self.jobs, "append_job_log") as warn:
            self.jobs._wait_submission_unknown_grace("grace", self.root, "one", lambda: True)
        self.assertGreaterEqual(now, 4.0)
        self.assertLessEqual(now, 4.05 + 1e-9)
        warn.assert_not_called()

    # Value: a finite override is honored, test-patched limits win, and idle submissions incur no sleep.
    def test_submission_grace_override_caps_and_no_unknown_fast_path(self):
        from workbench import jobs as jobs_mod

        def elapsed(override, items, *, patched_async=None, patched_max=None):
            from contextlib import ExitStack

            now = 0.0

            def sleep(seconds):
                nonlocal now
                now += seconds

            with ExitStack() as patches:
                patches.enter_context(mock.patch.dict(os.environ, {"H3_STOP_SUBMISSION_GRACE_SECONDS": override}))
                patches.enter_context(mock.patch.object(jobs_mod.time, "monotonic", side_effect=lambda: now))
                patches.enter_context(mock.patch.object(jobs_mod.time, "sleep", side_effect=sleep))
                patches.enter_context(mock.patch.object(jobs_mod, "unsettled_tasks", return_value=(items, False)))
                patches.enter_context(mock.patch.object(self.jobs, "append_job_log"))
                if patched_async is not None:
                    patches.enter_context(mock.patch.object(jobs_mod, "SUBMISSION_STOP_GRACE_ASYNC_SECONDS", patched_async))
                if patched_max is not None:
                    patches.enter_context(mock.patch.object(jobs_mod, "SUBMISSION_STOP_GRACE_MAX_SECONDS", patched_max))
                self.jobs._wait_submission_unknown_grace("grace", self.root, "one", lambda: True)
            return now

        unknown = [{"state": "submission_unknown"}]
        self.assertAlmostEqual(elapsed("0.15", unknown), 0.15)
        self.assertAlmostEqual(elapsed("1", unknown, patched_max=0.1), 0.1)
        self.assertAlmostEqual(elapsed("0", unknown, patched_async=0.1), 0.1)
        self.assertEqual(elapsed("30", []), 0.0)

    # Value: same-inode rotation with an unchanged first line must replay new errors, while an append can paginate normally.
    def test_log_cursor_resets_after_in_place_rewrite_with_same_header(self):
        identifier = "log"
        self.jobs.records[identifier] = {"id": identifier, "status": "failed"}
        log = self.storage / "jobs" / "log.log"
        log.write_bytes(b"header\n" + b"old line\n" * 20)
        first = self.jobs.read_log_chunk(identifier)
        with log.open("ab") as handle:
            handle.write(b"one more line\n")
        appended = self.jobs.read_log_chunk(identifier, offset=first["next_offset"], generation=first["generation"])
        self.assertEqual(appended["generation"], first["generation"])
        self.assertFalse(appended["reset"])
        self.assertEqual(appended["chunk"], "one more line\n")

        inode = log.stat().st_ino
        log.write_bytes(b"header\nERROR: new failure\n" + b"long padding\n" * 40)
        self.assertEqual(log.stat().st_ino, inode)
        self.assertGreater(log.stat().st_size, appended["next_offset"])
        rotated = self.jobs.read_log_chunk(identifier, offset=appended["next_offset"], generation=appended["generation"])
        self.assertTrue(rotated["reset"])
        self.assertEqual(rotated["offset"], 0)
        self.assertIn("ERROR: new failure", rotated["chunk"])


if __name__ == "__main__":
    unittest.main()
