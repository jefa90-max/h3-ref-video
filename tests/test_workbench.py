"""Offline regressions for the UI's CLI boundary; never contact paid services."""
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import ANY, patch

from PIL import Image

from h3ref import config, control, film, frames
from workbench.i18n import InputError
from workbench.inputs import preflight, validate
from workbench.jobs import command
from workbench.settings import save_env
from workbench import storyboard

ENGLISH_H3 = """subject_definitions:
A person.
summary:
A person walks.
retention_analysis:
Identity preserved.
detailed_description:
[Shot 1] A person walks outdoors.
overall_soundscape:
Footsteps.
non_diegetic_music:
N/A"""


class CliParity(unittest.TestCase):
    def test_paused_forced_check_does_not_require_a_vision_key(self):
        request = {"kind": "one", "demo": False, "prompt": ENGLISH_H3, "check": True}
        with patch("shutil.which", return_value="/fake/ffmpeg"):
            preflight(request, {"RUNNINGHUB_API_KEY": "fake-rh"})

    def test_english_six_sections_need_no_vision_or_rewrite_key(self):
        request = {"kind": "one", "demo": False, "prompt": ENGLISH_H3}
        with patch("shutil.which", return_value="/fake/ffmpeg"):
            preflight(request, {"RUNNINGHUB_API_KEY": "fake-rh"})

    def test_film_normalization_matches_cli_instead_of_extra_ui_rules(self):
        script = {"shots": [{"action": ""}, {"action": "walk", "start": 8},
                            {"action": "turn", "start": 0, "end": 0.1},
                            {"action": "stop", "start": "0", "end": "2.125"}]}
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "film.json"
            source.write_text(json.dumps(script), encoding="utf-8")
            actual = validate({"kind": "film", "demo": False, "film": script}, Path(temp))
            self.assertEqual(actual["film"]["shots"], film.load(source)["shots"])

    def test_film_reference_paths_use_the_json_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / "story"
            base.mkdir()
            Image.new("RGB", (10, 10)).save(base / "actor.png")
            script = {"cast": [{"name": "actor", "picture": "actor.png"}], "shots": [{"action": "actor walks"}]}
            actual = validate({"kind": "film", "demo": False, "film": script, "film_base_dir": "story"}, Path(temp))
            self.assertEqual(actual["film"]["cast"][0]["picture"], str((base / "actor.png").resolve()))

    def test_one_optional_flags_are_passed_to_the_original_cli(self):
        request = {"kind": "one", "demo": False, "output_dir": "/tmp/example", "seconds": 12,
                   "aspect": "9:16", "images": ["/tmp/actor.png"], "seed": 123, "check": True}
        argv = command(request, config.ROOT)
        self.assertIn("--check", argv)
        self.assertEqual(argv[argv.index("--seed") + 1], "123")

    def test_cached_film_resume_does_not_require_unused_model_keys(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            script = {"aspect": "9:16", "shots": [{"start": 0, "end": 5, "action": "walk"}]}
            segment = film.plan(script["shots"])[0]
            job = film.Job(out)
            job.put("segs", "0", h3=ENGLISH_H3, zh=film.compile_prompt(script, segment, [], 1), task="already-submitted")
            with patch("shutil.which", return_value="/fake/ffmpeg"):
                preflight({"kind": "film", "demo": False, "film": script, "frames": "none", "output_dir": str(out)},
                          {"RUNNINGHUB_API_KEY": "fake-rh"})


class RedoPreflight(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.out = Path(temporary.name)
        for name in ("frames", "clips"):
            (self.out / name).mkdir()
        self.script = {"aspect": "9:16", "shots": [
            {"start": i * 8, "end": (i + 1) * 8, "action": f"Object {i} moves"}
            for i in range(3)]}
        self.segments = film.plan(self.script["shots"])

    def completed_film(self, mode):
        job = film.Job(self.out)
        for segment in self.segments:
            number = segment["idx"] + 1
            clip = self.out / "clips" / f"seg{number}.mp4"
            clip.write_bytes(f"paid clip {number}".encode())
            (self.out / "clips" / f"seg{number}-last.jpg").write_bytes(b"tail")
            pictures = film.refs(self.script, segment, mode)
            for picture in pictures:
                if picture["kind"] == "frame":
                    (self.out / "frames" / f"s{number}-{picture['shot'] + 1}.png").write_bytes(b"opening")
            source = film.compile_prompt(self.script, segment, pictures, len(self.segments))
            reference = film.reference_version(film._picture_paths(job, segment, pictures))
            job.put("segs", str(segment["idx"]), zh=source, h3=ENGLISH_H3, h3_source=source,
                    h3_reference_version=reference, task=f"paid-task-{number}", file=str(clip), cny=1)
        request = {"kind": "film", "demo": False, "operation": "pipeline", "film": self.script,
                   "frames": mode, "output_dir": str(self.out), "redo": [2], "reset_applied": False}
        return job, request

    def test_changed_frame_redo_requires_text_key_without_mutating_paid_outputs(self):
        job, request = self.completed_film("shot")
        (self.out / "frames" / "s2-1.png").write_bytes(b"changed reviewed opening")
        before_state = job.file.read_bytes()
        before_clips = {path: path.read_bytes() for path in (self.out / "clips").glob("*")}
        with patch("shutil.which", return_value="/fake/ffmpeg"):
            with self.assertRaises(InputError) as caught:
                preflight(request, {"RUNNINGHUB_API_KEY": "offline"})
        self.assertEqual(caught.exception.key, "keys")
        self.assertIn("LLM_API_KEY", caught.exception.values["names"])
        self.assertEqual(job.file.read_bytes(), before_state)
        self.assertTrue(all(path.read_bytes() == content for path, content in before_clips.items()))

    def test_redo_checks_rewrite_keys_for_chained_successors_only(self):
        for mode, needs_key in (("shot", False), ("first", True), ("none", True)):
            with self.subTest(mode=mode):
                job, request = self.completed_film(mode)
                job.put("segs", "2", zh="previous source before the reviewed change")
                before_state = job.file.read_bytes()
                with patch("shutil.which", return_value="/fake/ffmpeg"):
                    if needs_key:
                        with self.assertRaises(InputError) as caught:
                            preflight(request, {"RUNNINGHUB_API_KEY": "offline"})
                        self.assertEqual(caught.exception.key, "keys")
                    else:
                        preflight(request, {"RUNNINGHUB_API_KEY": "offline"})
                self.assertEqual(job.file.read_bytes(), before_state)
                self.assertTrue((self.out / "clips" / "seg3.mp4").is_file())

    def test_applied_reset_keeps_the_accepted_task_frozen_without_a_text_key(self):
        job, request = self.completed_film("shot")
        (self.out / "frames" / "s2-1.png").write_bytes(b"changed opening")
        job.put("segs", "1", zh="accepted source", task="new-paid-task", file=None, cny=None)
        request["reset_applied"] = True
        before_state = job.file.read_bytes()
        with patch("shutil.which", return_value="/fake/ffmpeg"):
            preflight(request, {"RUNNINGHUB_API_KEY": "offline"})
        self.assertEqual(job.file.read_bytes(), before_state)
        self.assertEqual(film.Job(self.out).state["segs"]["1"]["task"], "new-paid-task")

    def test_direct_h3_override_redo_does_not_require_a_text_key(self):
        job, request = self.completed_film("shot")
        (self.out / "frames" / "s2-1.png").write_bytes(b"changed reviewed opening")
        job.put("segs", "1", prompt_override={"format": "h3", "text": ENGLISH_H3})
        before_state = job.file.read_bytes()
        with patch("shutil.which", return_value="/fake/ffmpeg"):
            preflight(request, {"RUNNINGHUB_API_KEY": "offline"})
        self.assertEqual(job.file.read_bytes(), before_state)


class ReviewState(unittest.TestCase):
    def test_interrupted_frame_backup_retains_complete_original(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            (out / "inputs").mkdir()
            (out / "frames").mkdir()
            script = {"aspect": "9:16", "shots": [{"start": 0, "end": 5, "action": "A ball rolls."}]}
            (out / "inputs" / "demo-film.json").write_text(json.dumps(script))
            target = out / "frames" / "s1-1.png"
            Image.new("RGB", (8, 8), "red").save(target)
            original = target.read_bytes()
            request = {"kind": "film", "demo": True, "frames": "shot", "operation": "frame",
                       "output_dir": str(out), "lang": "en"}
            pending = {"key": "s1-1", "prompt": "new light", "revision": "review",
                       "previous": {"cny": 0.2}, "task": None}
            (out / "inputs" / "frame-edit.json").write_text(json.dumps(pending))

            def interrupted_copy(source, destination, *, length):
                destination.write(source.read(10))
                raise OSError("backup interrupted")

            with patch.object(control.shutil, "copyfileobj", side_effect=interrupted_copy):
                with self.assertRaisesRegex(OSError, "backup interrupted"):
                    storyboard.regenerate(request)
            self.assertEqual(target.read_bytes(), original)
            # A previous version may have left its partial copy at the final backup path.
            (out / "inputs" / "previous-frame-review.png").write_bytes(original[:10])
            storyboard.regenerate(request)
            self.assertEqual((out / "inputs" / "previous-frame-review.png").read_bytes(), original)
            self.assertNotEqual(target.read_bytes(), original)
            storyboard.regenerate(request)
            self.assertAlmostEqual(storyboard.frame_records(request)["s1-1"]["cny"], 0.2)

    def test_finished_outputs_remain_viewable_when_source_image_is_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp).resolve()
            (out / "inputs").mkdir()
            (out / "frames").mkdir()
            path = out / "frames" / "s1-1.png"
            Image.new("RGB", (10, 10)).save(path)
            source = {"cast": [{"name": "actor", "picture": str(out / "moved-away.png")}],
                      "shots": [{"action": "actor walks", "start": 0, "end": 5}]}
            (out / "inputs" / "film.json").write_text(json.dumps(source))
            request = {"output_dir": str(out), "demo": False, "frames": "shot"}
            cards = storyboard.view(request, [{"path": str(path), "url": "/frame.png", "kind": "image"}], True)
            self.assertEqual(cards[0]["url"], "/frame.png")
            self.assertFalse(cards[0]["editable"])

    def test_frame_failure_keeps_old_image_and_resume_reuses_new_task(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp).resolve()
            (out / "inputs").mkdir()
            (out / "frames").mkdir()
            script = {"aspect": "9:16", "shots": [{"action": "walk", "start": 0, "end": 2},
                                                   {"action": "turn", "start": 2, "end": 4}]}
            (out / "inputs" / "film.json").write_text(json.dumps(script))
            anchor, target = out / "frames" / "s1-1.png", out / "frames" / "s1-2.png"
            Image.new("RGB", (10, 10), "red").save(anchor)
            Image.new("RGB", (10, 10), "green").save(target)
            original_anchor, original_target = anchor.read_bytes(), target.read_bytes()
            request = {"kind": "film", "demo": False, "operation": "frame", "frames": "shot", "output_dir": str(out), "lang": "en"}
            previous = {"task": "old-cloud-task", "prompt": "old prompt", "cny": 0.2, "file": str(target)}
            pending = {"key": "s1-2", "prompt": "new image prompt", "revision": "revision-1", "previous": previous, "task": None}
            (out / "inputs" / "frame-edit.json").write_text(json.dumps(pending))
            film.Job(out).put("frames", "s1-2", **previous)

            def download(url, path):
                Image.new("RGB", (10, 10), "blue").save(path)

            with patch.object(frames, "submit", return_value="new-cloud-task") as submit:
                with patch.object(frames, "poll", side_effect=RuntimeError("network disconnected")):
                    with self.assertRaises(RuntimeError):
                        storyboard.regenerate(request)
                self.assertEqual(target.read_bytes(), original_target)
                self.assertEqual(json.loads((out / "inputs" / "frame-edit.json").read_text())["task"], "new-cloud-task")
                with patch.object(frames, "poll", side_effect=[{"state": "running"}, {"state": "done", "url": "fake://image", "cny": 0.3}]), patch.object(frames.http, "download", side_effect=download):
                    storyboard.regenerate(request)
                storyboard.regenerate(request)  # Already applied: no second payment or cost addition.
                submit.assert_called_once_with("new image prompt", [], "9:16", before_submit=ANY)
            self.assertEqual(anchor.read_bytes(), original_anchor)
            self.assertNotEqual(target.read_bytes(), original_target)
            rec = film.Job(out).state["frames"]["s1-2"]
            self.assertEqual(rec["prompt"], "new image prompt")
            self.assertEqual(rec["task"], "new-cloud-task")
            self.assertAlmostEqual(rec["cny"], 0.5)
            self.assertEqual(storyboard.review_state(out)["dirty_segments"], [1])

    def test_cli_redo_rule_invalidates_only_the_required_segments(self):
        for mode, expected in (("shot", {"1"}), ("first", {"1", "2"})):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temp:
                job = film.Job(Path(temp))
                (job.dir / "clips").mkdir()
                for index in range(3):
                    clip = job.dir / "clips" / f"seg{index + 1}.mp4"
                    clip.write_bytes(b"complete clip")
                    job.put("segs", str(index), task=f"task-{index}", file=str(clip), cny=1,
                            h3="original", zh="script", subtitles={"checked": True})
                film.invalidate_segments(job, mode, [2])
                for index in range(3):
                    self.assertEqual("task" not in job.state["segs"][str(index)], str(index) in expected)
                    self.assertEqual((job.dir / "clips" / f"seg{index + 1}.mp4").exists(), str(index) not in expected)

    def test_retry_after_redo_keeps_the_new_cloud_task(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            (out / "inputs").mkdir()
            job = film.Job(out)
            clip = out / "clips" / "seg1.mp4"
            clip.parent.mkdir()
            clip.write_bytes(b"complete clip")
            job.put("segs", "0", task="old-task", file=str(clip), cny=1, h3=ENGLISH_H3, zh="original")
            request = {"kind": "film", "demo": False, "operation": "pipeline", "output_dir": str(out),
                       "frames": "shot", "redo": [1]}

            def first_run(*args):
                resumed = film.Job(out)
                self.assertNotIn("task", resumed.state["segs"]["0"])
                resumed.put("segs", "0", task="new-paid-task")
                raise RuntimeError("simulated network failure after submit")

            with patch.object(film, "run", side_effect=first_run):
                with self.assertRaises(RuntimeError):
                    storyboard.run(request)
            request = json.loads((out / "inputs" / "request.json").read_text())
            with patch.object(film, "run") as original_pipeline:
                storyboard.run(request)
                original_pipeline.assert_called_once()
            self.assertEqual(film.Job(out).state["segs"]["0"]["task"], "new-paid-task")


class LocalSettings(unittest.TestCase):
    def test_env_save_is_private_and_preserves_unrelated_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ".env"
            path.write_text("# comment\nRUNNINGHUB_API_KEY=old\nIMAGE_QUALITY=high\nRUNNINGHUB_API_KEY=duplicate\n")
            save_env(path, {"RUNNINGHUB_API_KEY": "fake-new", "APIMART_API_KEY": "fake-image"})
            saved = path.read_text()
            self.assertIn("# comment\n", saved)
            self.assertIn("IMAGE_QUALITY=high", saved)
            self.assertEqual(saved.count("RUNNINGHUB_API_KEY="), 1)
            self.assertIn("APIMART_API_KEY=fake-image", saved)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class DocSmokeTest(unittest.TestCase):
    """DX-H7: Automated bilingual end-to-end smoke test matching docs/workbench.md offline & job-control contracts."""

    def test_first_offline_job_and_job_control_docs_smoke_bilingual(self):
        import time
        from workbench.server import create_app

        doc_text = (Path(__file__).resolve().parents[1] / "docs" / "workbench.md").read_text(encoding="utf-8")
        self.assertIn('id="first-offline-job"', doc_text)
        self.assertIn('id="job-control-errors"', doc_text)
        self.assertIn("scripts/prepare_downgrade.py", doc_text)

        for lang in ("zh-CN", "en"):
            with self.subTest(lang=lang), tempfile.TemporaryDirectory() as temp, ExitStack() as cleanup:
                root = Path(temp)
                clean_env = {"PATH": os.environ.get("PATH", "")}
                if os.name == "nt":
                    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
                                "SYSTEMDRIVE", "PYTHONUTF8", "LOCALAPPDATA", "APPDATA", "USERPROFILE"):
                        if key in os.environ:
                            clean_env[key] = os.environ[key]
                with patch.dict(os.environ, clean_env, clear=True):
                    app = create_app(root / ".workbench", root / ".env")
                cleanup.callback(app.extensions["jobs"].close)
                client = app.test_client()
                headers = {"Origin": "http://localhost", "X-Workbench": "1", "Accept-Language": lang}

                # 1. Fetch example script and launch offline demo film (stops at frame review).
                ex_resp = client.get("/api/film/example", headers={"Accept-Language": lang})
                self.assertEqual(ex_resp.status_code, 200)
                example_film = json.loads(ex_resp.get_data(as_text=True))
                demo_out = root / "jobs" / f"smoke-{lang}"
                create_resp = client.post(
                    "/api/jobs",
                    json={
                        "kind": "film",
                        "demo": True,
                        "demo_placeholders": True,
                        "frames": "shot",
                        "output_dir": str(demo_out),
                        "film": example_film,
                        "reference_bindings": {},
                    },
                    headers=headers,
                )
                self.assertEqual(create_resp.status_code, 201, create_resp.get_json())
                job_id = create_resp.get_json()["id"]

                # 2. Bounded poll with ?include_logs=0 until review_needed, plus incremental /logs.
                deadline = time.monotonic() + 20.0
                snap = None
                while time.monotonic() < deadline:
                    snap = client.get(f"/api/jobs/{job_id}?include_logs=0", headers={"Accept-Language": lang}).get_json()
                    self.assertIsNone(snap["logs"])
                    if (snap["status"] == "succeeded" and snap["review_needed"]) or snap["status"] in ("failed", "stopped", "interrupted"):
                        break
                    time.sleep(0.05)
                self.assertEqual(snap["status"], "succeeded", snap.get("error") or snap)
                self.assertTrue(snap["review_needed"])
                log_resp = client.get(f"/api/jobs/{job_id}/logs?offset=0&limit=100000", headers={"Accept-Language": lang})
                self.assertEqual(log_resp.status_code, 200)
                self.assertGreater(log_resp.get_json()["next_offset"], 0)

                # 3. Review confirmation -> /continue -> poll until final film + report.md complete.
                cont = client.post(
                    f"/api/jobs/{job_id}/continue",
                    json={"review_version": snap["review"]["version"], "approved": True},
                    headers=headers,
                )
                self.assertEqual(cont.status_code, 200, cont.get_json())
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    snap = client.get(f"/api/jobs/{job_id}?include_logs=0", headers={"Accept-Language": lang}).get_json()
                    if (snap["status"] == "succeeded" and not snap["review_needed"]) or snap["status"] in ("failed", "stopped", "interrupted"):
                        break
                    time.sleep(0.05)
                self.assertEqual(snap["status"], "succeeded", snap.get("error") or snap)
                artifact_names = {a["name"] for a in snap["artifacts"]}
                self.assertIn("report.md", artifact_names)

                # 4. Documented RFC 9457 job-control error contracts in this locale.
                no_hdr = client.post(f"/api/jobs/{job_id}/pause", headers={"Origin": "http://localhost", "Accept-Language": lang})
                self.assertEqual(no_hdr.status_code, 400)
                self.assertEqual(no_hdr.mimetype, "application/problem+json")
                self.assertEqual(no_hdr.get_json()["code"], "origin")

                not_act = client.post(f"/api/jobs/{job_id}/pause", headers=headers)
                self.assertEqual(not_act.status_code, 400)
                self.assertEqual(not_act.mimetype, "application/problem+json")
                self.assertEqual(not_act.get_json()["code"], "job_not_active")

                mismatch = client.post(f"/api/jobs/{job_id}/stop", json={"operation_id": "stale-op"}, headers=headers)
                self.assertEqual(mismatch.status_code, 409)
                self.assertEqual(mismatch.get_json()["code"], "job_operation_mismatch")

                bad_off = client.get(f"/api/jobs/{job_id}/logs?offset=abc", headers={"Accept-Language": lang})
                self.assertEqual(bad_off.status_code, 400)
                self.assertEqual(bad_off.get_json()["code"], "invalid_log_offset")

                bad_path = client.post(f"/api/jobs/{job_id}/open-folder", json={"path": "/tmp"}, headers=headers)
                self.assertEqual(bad_path.status_code, 400)
                self.assertEqual(bad_path.get_json()["code"], "open_folder_client_path_forbidden")

                pf = client.get(f"/api/jobs/{job_id}/prefill", headers={"Accept-Language": lang})
                self.assertEqual(pf.status_code, 200)
                self.assertTrue(pf.get_json()["demo_placeholders"])

                out_dir = Path(snap["output_dir"])
                deleted = client.delete(f"/api/jobs/{job_id}", headers=headers)
                self.assertEqual(deleted.status_code, 200)
                self.assertEqual(deleted.get_json(), {"deleted": True, "id": job_id})
                self.assertTrue(out_dir.is_dir())


if __name__ == "__main__":
    unittest.main()
