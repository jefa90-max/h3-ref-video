"""Offline regressions for Run 7 Pass 2 paid media recovery."""

from contextlib import redirect_stderr, redirect_stdout
import errno
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

from h3ref import check, comfy, config, control, film, frames, http, media, rh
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

    def test_last_frame_falls_back_when_audio_outlasts_video(self):
        self.clip.write_bytes(b"paid clip")
        tail = self.clip.with_name("seg1-last.jpg")
        staging_dirs = []

        def extract(*args):
            target = Path(args[-1])
            staging_dirs.append(target.parent)
            self.assertEqual(tail.read_bytes(), b"previous tail")
            if "-sseof" in args:
                # Every container-relative seek starts in the audio-only part.
                if needs_full_range and "yuvj420p" not in args:
                    raise subprocess.CalledProcessError(1, "ffmpeg", stderr=b"Non full-range YUV is non-standard")
                target.write_bytes(b"")
            else:
                self.assertFalse(target.exists())
                self.assertNotIn("-frames:v", args)
                target.write_bytes(b"first video frame")
                target.write_bytes(b"last video frame")

        for needs_full_range in (False, True):
            with self.subTest(needs_full_range=needs_full_range):
                tail.write_bytes(b"previous tail")
                with mock.patch.object(media, "ff", side_effect=extract):
                    self.assertEqual(media.last_frame(self.clip, tail), tail)
                self.assertEqual(tail.read_bytes(), b"last video frame")
        self.assertTrue(all(path != tail.parent and not path.exists() for path in staging_dirs))

    def test_expired_segment_preserves_valid_clip_when_tail_extraction_fails(self):
        for phase, retry_download in (("download", False), ("tail", False), ("tail", True)):
            with self.subTest(phase=phase, retry_download=retry_download):
                self.clip.write_bytes(b"paid clip")
                self.job.state["segs"]["0"] = {"task": "paid", "media_task": "paid", "phase": phase,
                                               "file": str(self.clip) if phase == "tail" else None, "cny": 1}
                self.job.save()
                error = RuntimeError(f"last_frame failed to extract a frame from {self.clip}")
                with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
                     mock.patch.object(media, "duration", return_value=8) as probe, \
                     mock.patch.object(media, "last_frame", side_effect=error), \
                     self.assertRaises(RuntimeError) as raised:
                    film._generate_segment(self.job, self.script, {"idx": 0}, [], retry_download=retry_download)
                self.assertTrue(self.clip.is_file(), "the only paid clip was deleted")
                self.assertIs(raised.exception, error)
                probe.assert_called_once_with(self.clip, require_video=True)
                saved = film.Job(self.out).state["segs"]["0"]
                self.assertEqual((saved["phase"], saved["file"], saved["media_task"]), ("tail", str(self.clip), "paid"))
                self.assertFalse(saved.get("terminal_failed"))

    def test_expired_segment_rejects_audio_only_local_media(self):
        self.clip.write_bytes(b"audio only")
        self.job.put("segs", "0", task="paid", media_task="paid", phase="download", file=None)
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", side_effect=lambda _, *, require_video=False: 0 if require_video else 8), \
             mock.patch.object(media, "last_frame") as extract:
            with self.assertRaisesRegex(RuntimeError, "expired"):
                self.generate()
        extract.assert_not_called()
        self.assertFalse(self.clip.exists())
        self.assertTrue(film.Job(self.out).state["segs"]["0"]["terminal_failed"])

    # Value: protects=expired segment recovery preserves bound paid clip on environmental duration probe error and unlinks on corrupt probe error; fails_when=is_corrupt_media_tail_error guard in _generate_segment is removed or inverted, deleting paid clips on transient ffprobe failure; why_new=existing film._generate_segment expiry tests return numeric durations and never exercise the CalledProcessError handler; seam=none; no_claim=real ffprobe process execution (mocked rh.poll and media.duration; unit only)
    def test_expired_segment_duration_probe_error_preserves_paid_clip_or_unlinks_corrupt(self):
        self.clip.write_bytes(b"paid clip")
        self.job.state["segs"]["0"] = {"task": "paid", "media_task": "paid", "phase": "download", "file": None, "cny": 1}
        self.job.save()
        env_error = subprocess.CalledProcessError(1, ["ffprobe"], stderr="clip.mp4: Permission denied")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", side_effect=env_error) as probe, \
             mock.patch.object(media, "last_frame") as extract, \
             self.assertRaises(subprocess.CalledProcessError) as raised:
            self.generate()
        self.assertIs(raised.exception, env_error)
        probe.assert_called_once_with(self.clip, require_video=True)
        extract.assert_not_called()
        self.assertEqual(self.clip.read_bytes(), b"paid clip")
        saved = film.Job(self.out).state["segs"]["0"]
        self.assertEqual(saved["task"], "paid")
        self.assertFalse(saved.get("terminal_failed"))

        tail = self.clip.with_name("seg1-last.jpg")
        tail.write_bytes(b"stale tail")
        corrupt_error = subprocess.CalledProcessError(1, ["ffprobe"], stderr="clip.mp4: Invalid data found")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", side_effect=corrupt_error), \
             mock.patch.object(media, "last_frame") as extract, \
             self.assertRaisesRegex(RuntimeError, "expired"):
            self.generate()
        extract.assert_not_called()
        self.assertFalse(self.clip.exists())
        self.assertFalse(tail.exists())
        self.assertTrue(film.Job(self.out).state["segs"]["0"]["terminal_failed"])

    def test_regeneration_keeps_valid_staged_clip_after_tail_failure(self):
        stage_dir = self.out / "inputs/segment-edit"
        candidate = stage_dir / "clips/seg1.mp4"
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b"paid candidate")
        film.Job(stage_dir).put("segs", "0", task="paid", media_task="paid", phase="tail", file=str(candidate), cny=1)
        jobs.write_json(self.out / "inputs/segment-edit.json", {"revision": "edit", "number": 1, "previous": {}})
        request = {**self.request, "operation": "segment", "segment": 1, "segment_revision": "edit", "frames": "none"}
        error = RuntimeError(f"last_frame failed to extract a frame from {candidate}")
        with mock.patch.object(rh, "poll", return_value={"state": "failed", "error": "expired"}), \
             mock.patch.object(media, "duration", return_value=8), \
             mock.patch.object(media, "last_frame", side_effect=error), \
             self.assertRaises(RuntimeError) as raised:
            segments.regenerate(request)
        self.assertTrue(candidate.is_file(), "the only staged paid clip was deleted")
        self.assertIs(raised.exception, error)
        saved = film.Job(stage_dir).state["segs"]["0"]
        self.assertEqual((saved["phase"], saved["media_task"]), ("tail", "paid"))
        self.assertFalse(saved.get("terminal_failed"))
        self.assertFalse(self.clip.exists())

    def test_unreadable_frame_does_not_stop_later_shots(self):
        self.script["shots"] = [{"start": 0, "end": 4, "action": "Walk."},
                                {"start": 4, "end": 8, "action": "Stop."}]
        planned = film.plan(self.script["shots"])
        pictures = {0: film.refs(self.script, planned[0], "shot")}
        (self.out / "frames/s1-1.png").mkdir()
        healthy = self.out / "frames/s1-2.png"
        for drain_only in (True, False):
            with self.subTest(drain_only=drain_only):
                healthy.unlink(missing_ok=True)
                self.job.state["frames"] = ({"s1-1": {"task": "blocked"}, "s1-2": {"task": "paid"}}
                                            if drain_only else {})
                self.job.save()

                def draw(_, __, ___, target, *, task, record, **kwargs):
                    self.assertEqual(target, healthy)
                    self.assertEqual(task, "paid" if drain_only else None)
                    if not task:
                        record(task="new")
                    target.write_bytes(b"healthy frame")
                    return 1

                with mock.patch.object(frames, "draw", side_effect=draw):
                    try:
                        failures = film.stage_frames(self.job, self.script, planned, pictures, resume_tasks=True,
                                                     optimize_storyboard=False, drain_only=drain_only)
                    except OSError as exc:
                        self.fail(f"A per-shot file probe stopped the remaining shots: {exc}")
                self.assertEqual(failures, ["s1-1"])
                self.assertEqual(healthy.read_bytes(), b"healthy frame")
                saved = film.Job(self.out).state["frames"]
                self.assertTrue(saved["s1-1"].get("error"))
                self.assertEqual(saved["s1-1"].get("task"), "blocked" if drain_only else None)
                self.assertEqual(saved["s1-2"]["billed_task"], "paid" if drain_only else "new")

    @unittest.skipIf(os.name == "nt", "Darwin APFS case-sensitivity filesystem tests require PosixPath semantics")
    def test_create_rejects_case_variant_storage_and_cleans_allocated_directory(self):
        payload = {"kind": "one", "demo": True, "prompt": "Walk."}
        for allocated in (False, True):
            with self.subTest(allocated=allocated):
                root = self.out / ("auto" if allocated else "direct")
                runner = jobs.Jobs(root, root / ".workbench")
                self.addCleanup(runner.close)
                alias = root / ".WORKBENCH"
                alias.mkdir(exist_ok=True)
                output = alias / "job1"
                request = {**payload, **({"output_root": str(alias)} if allocated else {"output_dir": str(output)})}
                if allocated:
                    output.mkdir()
                # Emulate case-insensitive APFS without depending on the host filesystem.
                with mock.patch.object(jobs.sys, "platform", "darwin"), \
                     mock.patch.object(jobs.os, "pathconf", return_value=0, create=True), \
                     mock.patch.object(type(output), "resolve", return_value=output), \
                     mock.patch.object(jobs, "create_output_directory", return_value=output), \
                     mock.patch.object(runner, "launch"), \
                     self.assertRaises(InputError) as raised:
                    runner.create(request, {}, "en")
                self.assertEqual(raised.exception.key, "output_reserved")
                self.assertEqual(raised.exception.values["path"], str(output))
                self.assertFalse(output.exists())
                self.assertEqual(runner.records, {})

    # Value: protects=Jobs.create walks ancestors for missing output_dir on darwin APFS and permits case-variant paths on case-sensitive volumes; fails_when=pathconf OSError on nonexistent output_dir skips ancestor lookup or case-sensitive darwin volumes falsely reject output_dir; why_new=test_create_rejects_case_variant_storage_and_cleans_allocated_directory mocks pathconf returning 0 even on missing leaf paths; seam=none; no_claim=real APFS volume mounting (mocked sys.platform, os.pathconf, Path.resolve, and runner.launch; unit only)
    @unittest.skipIf(os.name == "nt", "Darwin APFS case-sensitivity filesystem tests require PosixPath semantics")
    def test_create_walks_ancestors_for_missing_output_dir_and_respects_case_sensitive_apfs(self):
        payload = {"kind": "one", "demo": True, "prompt": "Walk."}
        orig_resolve = Path.resolve
        for case_sensitive in (0, 1):
            with self.subTest(case_sensitive=case_sensitive):
                root = self.out / f"apfs-cs-{case_sensitive}"
                runner = jobs.Jobs(root, root / ".workbench")
                self.addCleanup(runner.close)
                alias = root / ".WORKBENCH"
                alias.mkdir(exist_ok=True)
                output = alias / "job1"
                probed = []

                def fake_pathconf(path, name):
                    self.assertEqual(name, 11)
                    candidate = Path(path)
                    probed.append(candidate)
                    if candidate.name == "job1":
                        raise FileNotFoundError(str(candidate))
                    return case_sensitive

                def keep_case_resolve(path, *args, **kwargs):
                    return output if path == output else orig_resolve(path, *args, **kwargs)

                request = {**payload, "output_dir": str(output)}
                with mock.patch.object(jobs.sys, "platform", "darwin"), \
                     mock.patch.object(jobs.os.path, "normcase", side_effect=lambda value: value), \
                     mock.patch.object(jobs.os, "pathconf", side_effect=fake_pathconf, create=True), \
                     mock.patch.object(type(output), "resolve", keep_case_resolve), \
                     mock.patch.object(runner, "launch"):
                    if case_sensitive == 0:
                        with self.assertRaises(InputError) as raised:
                            runner.create(request, {}, "en")
                        self.assertEqual(raised.exception.key, "output_reserved")
                        self.assertFalse(output.exists())
                        self.assertEqual(runner.records, {})
                    else:
                        snapshot = runner.create(request, {}, "en")
                        self.assertEqual(snapshot["output_dir"], str(output))
                        self.assertEqual(len(runner.records), 1)
                self.assertGreaterEqual(len(probed), 2)
                self.assertEqual(probed[0].name, "job1")
                self.assertEqual(probed[1], probed[0].parent)

    def test_darwin_output_overlap_uses_nearest_existing_ancestor_case_sensitivity(self):
        output = PurePosixPath("/root/.WORKBENCH/job1")
        storage = PurePosixPath("/root/.workbench")
        for case_sensitive, overlaps in ((0, True), (1, False)):
            with self.subTest(case_sensitive=case_sensitive):
                pathconf = mock.Mock(side_effect=[FileNotFoundError(str(output)), case_sensitive])
                darwin_os = SimpleNamespace(path=posixpath, fspath=os.fspath, pathconf=pathconf)
                with mock.patch.object(jobs, "Path", PurePosixPath), \
                     mock.patch.object(jobs, "sys", SimpleNamespace(platform="darwin")), \
                     mock.patch.object(jobs, "os", darwin_os), \
                     mock.patch.object(control, "_normalize_platform_root_alias", side_effect=lambda path: path):
                    self.assertIs(jobs._output_paths_overlap(output, storage), overlaps)
                self.assertEqual(pathconf.call_args_list, [mock.call(output, 11), mock.call(output.parent, 11)])

    def one(self, *, check_subtitles=False):
        spec = importlib.util.spec_from_file_location("h3_cli_r7p2", Path(__file__).parents[1] / "h3ref.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        cli._cmd_one_locked(SimpleNamespace(image=[], seed=1, seconds=8, aspect="9:16", check=check_subtitles), self.out)

    def test_bound_video_download_keeps_old_clip_until_durable_publication(self):
        for provider, backend, tail in (("runninghub", http, None),
                                        ("comfyui", comfy, self.clip.with_suffix(".jpg"))):
            with self.subTest(provider=provider):
                self.clip.write_bytes(b"old clip")

                def download(_, target):
                    target.write_bytes(b"new clip")
                    self.assertEqual(self.clip.read_bytes(), b"old clip")
                    self.assertEqual(target.parent.parent, self.clip.parent)

                with mock.patch.object(backend, "download", side_effect=download), \
                     mock.patch.object(control, "publish_staged_regular_file",
                                       wraps=control.publish_staged_regular_file) as publish:
                    film._publish_video_download("fixture", self.clip, key="0", provider=provider, tail=tail)
                publish.assert_called_once()
                self.assertEqual(self.clip.read_bytes(), b"new clip")
                self.assertEqual(list(self.clip.parent.glob(".video-*")), [])

    def test_bound_video_download_rejects_symlinked_parent(self):
        linked = self.out / "linked"
        self.symlink_or_skip(linked, self.clip.parent)
        with mock.patch.object(http, "download", side_effect=lambda _, target: target.write_bytes(b"clip")), \
             self.assertRaises(OSError):
            film._publish_video_download("fixture", linked / self.clip.name, key="0", provider="runninghub")
        self.assertFalse(self.clip.exists())

    def test_one_recovers_published_download_without_provider(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"published clip")
        for drain in ("0", "1"):
            with self.subTest(drain=drain):
                billing = {"cny": 1.5, "coins": 3, "run_s": 4, "billing_complete": drain == "0"}
                jobs.write_json(self.job.file, {
                    "file": None, "task": "paid", "media_task": "paid", "phase": "download", **billing,
                })
                with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": drain}), \
                     mock.patch.object(rh, "poll", side_effect=AssertionError("local recovery must not poll")), \
                     mock.patch.object(media, "duration", return_value=8) as duration:
                    self.one()
                duration.assert_called_once_with(clip, require_video=True)
                saved = json.loads(self.job.file.read_text())
                self.assertEqual({field: saved[field] for field in billing}, billing)
                self.assertEqual(saved["file"], str(clip))
                self.assertNotIn("phase", saved)
                self.assertNotIn("media_task", saved)

    def test_one_removes_corrupt_download_before_polling_again(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"corrupt clip")
        jobs.write_json(self.job.file, {
            "file": None, "task": "paid", "media_task": "paid", "phase": "download",
            "cny": 1, "billing_complete": True, "billed_task": "paid",
        })

        def poll(task):
            self.assertFalse(clip.exists())
            return {"state": "done", "cny": 1, "url": "fixture"}

        with mock.patch.object(rh, "poll", side_effect=poll), \
             mock.patch.object(http, "download", side_effect=lambda _, target: target.write_bytes(b"valid clip")), \
             mock.patch.object(media, "duration", side_effect=[0, 8]):
            self.one()
        self.assertEqual(clip.read_bytes(), b"valid clip")
        self.assertEqual(json.loads(self.job.file.read_text())["cny"], 1)

    def test_one_resumes_paused_subtitle_check_after_video_completion(self):
        clip = self.out / "clip.mp4"
        clip.write_bytes(b"published clip")
        jobs.write_json(self.job.file, {"file": str(clip), "task": "paid", "cny": 1})
        result = {"burned_text": True, "text": "fixture subtitle"}
        output = io.StringIO()
        with mock.patch.object(config, "SUBTITLE_CHECKS_ENABLED", True), \
             mock.patch.object(rh, "poll", side_effect=AssertionError("finished video must not poll")), \
             mock.patch.object(check, "subtitles", side_effect=[control.JobPaused(), result]) as subtitles, \
             redirect_stdout(output):
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "1"}):
                self.one(check_subtitles=True)
                subtitles.assert_not_called()
            with mock.patch.dict(os.environ, {"H3_DRAIN_ONLY": "0"}):
                with self.assertRaises(control.JobPaused):
                    self.one(check_subtitles=True)
                self.assertNotIn("subtitles", json.loads(self.job.file.read_text()))
                self.one(check_subtitles=True)
                self.one(check_subtitles=True)
        self.assertEqual(subtitles.call_count, 2)
        self.assertEqual(json.loads(self.job.file.read_text())["subtitles"], result)
        self.assertIn("fixture subtitle", output.getvalue())

    def test_downgrade_holds_distinct_historical_locks_even_with_zero_inodes(self):
        runner = self.runner(operation="pipeline")
        historical = []
        for status in ("succeeded", "failed", "interrupted"):
            out = self.out / status
            (out / "inputs").mkdir(parents=True)
            (out / "inputs/worker.lock").touch()
            runner.save({"id": status, "kind": "one", "status": status, "output_dir": str(out)})
            historical.append(out)
        for name in ("no-inputs", "no-lock"):
            out = self.out / name
            out.mkdir()
            if name == "no-lock":
                (out / "inputs").mkdir()
            runner.save({"id": name, "kind": "one", "status": "succeeded", "output_dir": str(out)})

        signature = prepare_downgrade._inputs_signature
        writes = []

        def zero_inode(out):
            state, identity = signature(out)
            return state, (identity[0], 0) if identity else None

        def write(path, record):
            writes.append([prepare_downgrade._probe_downgrade_worker_lock(out) for out in historical])
            jobs.write_json(path, record)

        with mock.patch.object(prepare_downgrade, "_inputs_signature", side_effect=zero_inode), \
             mock.patch.object(prepare_downgrade, "write_json", side_effect=write):
            self.assertEqual(prepare_downgrade.prepare_downgrade(runner.storage), (1, ["job"], []))
        self.assertEqual(writes, [["held", "held", "held"]])
        self.assertFalse((self.out / "no-lock/inputs/worker.lock").exists())
        self.assertFalse((self.out / "no-inputs/inputs").exists())

    def test_downgrade_revalidates_historical_state_after_locking(self):
        runner = self.runner(operation="pipeline")
        out = self.out / "historical"
        (out / "inputs").mkdir(parents=True)
        (out / "inputs/worker.lock").touch()
        runner.save({"id": "historical", "kind": "one", "status": "succeeded", "output_dir": str(out)})
        inspect = prepare_downgrade._inspect_one

        def inspect_after_change(out_dir, record):
            fingerprint = inspect(out_dir, record)
            if not (out_dir / "state.json").exists():
                jobs.write_json(out_dir / "state.json", {"h3": "changed after preflight"})
            return fingerprint

        with mock.patch.object(prepare_downgrade, "_inspect_one", side_effect=inspect_after_change):
            count, ids, blockers = prepare_downgrade.prepare_downgrade(runner.storage)
        self.assertEqual((count, ids), (0, []))
        self.assertIn("state or request changed after preflight", str(blockers))
        self.assertEqual(json.loads((runner.storage / "jobs/job.json").read_text())["status"], "paused")

    def test_downgrade_rolls_back_if_historical_lock_appears_during_conversion(self):
        runner = self.runner(operation="pipeline")
        out = self.out / "historical"
        (out / "inputs").mkdir(parents=True)
        runner.save({"id": "historical", "kind": "one", "status": "succeeded", "output_dir": str(out)})
        record_path = runner.storage / "jobs/job.json"
        original = record_path.read_bytes()

        def write(path, record):
            jobs.write_json(path, record)
            (out / "inputs/worker.lock").touch()

        with mock.patch.object(prepare_downgrade, "write_json", side_effect=write):
            count, ids, blockers = prepare_downgrade.prepare_downgrade(runner.storage)
        self.assertEqual((count, ids), (0, []))
        self.assertIn("historical", str(blockers))
        self.assertEqual(record_path.read_bytes(), original)

    def test_downgrade_refuses_conversion_if_historical_lock_exceeds_fd_limit(self):
        runner = self.runner(operation="pipeline")
        out = self.out / "historical"
        (out / "inputs").mkdir(parents=True)
        (out / "inputs/worker.lock").touch()
        runner.save({"id": "historical", "kind": "one", "status": "succeeded", "output_dir": str(out)})
        acquire = prepare_downgrade._acquire_downgrade_lock

        def acquire_with_limit(out_dir, **kwargs):
            if out_dir == out:
                raise OSError(errno.EMFILE, "historical lock exceeds descriptor limit")
            return acquire(out_dir, **kwargs)

        with mock.patch.object(prepare_downgrade, "_acquire_downgrade_lock", side_effect=acquire_with_limit):
            count, ids, blockers = prepare_downgrade.prepare_downgrade(runner.storage)
        self.assertEqual((count, ids), (0, []))
        self.assertIn("historical", str(blockers))
        self.assertEqual(json.loads((runner.storage / "jobs/job.json").read_text())["status"], "paused")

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

    # Value: protects=scripts/prepare_downgrade.py _inspect_one submission_unknown-with-task gate and segment=True coins/run_s validation in _inspect_one and _inspect_film segment-edit.json:previous; fails_when=_inspect_one skips submission_unknown when task is present or _check_record_billing omits segment=True allowing corrupt coins/run_s through downgrade; why_new=existing test_r7p2_backend.py downgrade tests only cover film live/staged segs and never exercise _inspect_one submission_unknown+task, _inspect_one invalid coins/run_s, or segment-edit.json:previous invalid coins/run_s; seam=none; no_claim=older release runtime execution after downgrade
    def test_downgrade_refuses_one_submission_unknown_and_invalid_segment_metrics(self):
        one_clip = self.out / "clip.mp4"
        one_clip.write_bytes(b"settled clip")
        jobs.write_json(self.job.file, {"task": "paid", "cny": 1, "coins": 0, "run_s": 0})
        self.assertIsInstance(prepare_downgrade._inspect_one(self.out, {"status": "paused"}), bytes)
        jobs.write_json(self.job.file, {"task": "paid", "submission_unknown": True, "cny": 1})
        with self.assertRaisesRegex(ValueError, "single-clip paid task state is incomplete"):
            prepare_downgrade._inspect_one(self.out, {"status": "paused"})
        for metric in ("coins", "run_s"):
            with self.subTest(scope="one", metric=metric):
                jobs.write_json(self.job.file, {"task": "paid", "cny": 1, metric: -5})
                with self.assertRaisesRegex(ValueError, "state.json"):
                    prepare_downgrade._inspect_one(self.out, {"status": "paused"})
        one_clip.unlink()
        runner = self.runner(operation="pipeline")
        record = runner.records["job"]
        jobs.write_json(self.job.file, {"segs": {}, "frames": {}})
        film.Job(self.out / "inputs/segment-edit").save()
        jobs.write_json(self.out / "inputs/segment-edit.json",
                        {"revision": "edit", "number": 1, "previous": {"cny": 1, "coins": 0, "run_s": 0}})
        self.assertIsInstance(prepare_downgrade._inspect_film(self.out, record), tuple)
        for metric in ("coins", "run_s"):
            with self.subTest(scope="segment-edit:previous", metric=metric):
                jobs.write_json(self.out / "inputs/segment-edit.json",
                                {"revision": "edit", "number": 1, "previous": {"cny": 1, metric: -5}})
                with self.assertRaisesRegex(ValueError, "inputs/segment-edit.json:previous"):
                    prepare_downgrade._inspect_film(self.out, record)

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
