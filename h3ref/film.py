"""A storyboard (film.json) in, a finished film out: segments of up to 15 s cut at shot boundaries, a storyboard frame
for every shot, each segment's prompt written the way you'd write it for Seedance and rewritten into H3's official
format, generated on RunningHub, checked for burned subtitles, joined. Every paid step is recorded in state.json before
it is waited on, so `run` again resumes instead of paying twice.

Frame modes (--frames):
  shot   a frame for every shot, each the first frame of its [Shot N] (default; segments are independent and run at once)
  first  one frame per segment for its first shot; later segments also get the previous segment's last frame
  none   no frames: characters and setting from words and pictures alone, segments chained on the last frame
"""
import copy
import contextvars
import errno
import hashlib
import json
import math
import os
import random
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import check, comfy, config, control, frames, http, media, preflight, rewrite, rh, staging
from .i18n import message
from .preflight import (
    DIALOGUE_RATE_CONFIG, FilmValidationError, check_dialogue_budget, escape_markdown_cell,
    inspect_dialogue_budget, normalize_shots, normalize_speech, sanitize_line_preview,
)
from .staging import deduplicate_paths, group_cast_by_picture

GROUP_WORDS = ("两人", "二人", "三人", "四人", "俩", "大家", "众人", "所有人", "他们", "她们", "全员", "everyone", "both")
LANG = {"zh": "中文", "en": "英文", "ja": "日文", "ko": "韩文", "es": "西班牙文", "pt": "葡萄牙文"}
ORIENT = {"9:16": "竖屏", "16:9": "横屏", "1:1": "方形"}
RULES = ("完整表现动作的原因、接触和结果，动作真实连续，不要静态立绘晃动；角色不互换外观，道具不凭空出现或消失，不增加额外人物。"
         "画风全片统一为上面写的风格；每个角色全片是同一位演员，长相、发型、妆容和服装前后一致；"
         "画面里不出现字幕和文字，包装和道具上不印可读的字，只用图案和颜色区分；不出现任何真实品牌的标志。")


def _is_trycloudflare_url(url: str | None) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    return parts.scheme.lower() == "https" and host.endswith(".trycloudflare.com") and len(host) > len(".trycloudflare.com")


_DRAIN_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar("h3ref_film_drain_only", default=False)


def _is_drain_only(drain_only: bool = False) -> bool:
    return bool(drain_only or _DRAIN_ONLY.get() or os.environ.get("H3_DRAIN_ONLY") == "1")


def _safe_video_settings(drain_only: bool = False) -> dict:
    try:
        return config.video_settings()
    except ValueError:
        if not _is_drain_only(drain_only):
            raise
        return config.video_settings(config.drain_video_env())


def _relocate_trycloudflare_endpoint(job, seg_idx: int, rec: dict, endpoint_url: str | None) -> str | None:
    if not endpoint_url or not _is_trycloudflare_url(endpoint_url):
        return endpoint_url
    task_id = str(rec.get("task") or "").strip()
    if not task_id:
        return endpoint_url
    drain_mode = _is_drain_only()
    cur_urls = _safe_video_settings(drain_mode)["comfyui_urls"]
    if endpoint_url in cur_urls:
        return endpoint_url
    for cand in cur_urls:
        if cand == endpoint_url or not _is_trycloudflare_url(cand):
            continue
        try:
            comfy.assert_resume_endpoint_key_allowed(
                cand, expected_key_fp=rec.get("comfyui_key_fp"), allow_invalid_config=drain_mode
            )
        except RuntimeError:
            continue
        if comfy.has_task(task_id, base_url=cand):
            job.log("relocate", f"seg{seg_idx + 1}", f"{comfy.endpoint_label(endpoint_url)} -> {comfy.endpoint_label(cand)}")
            job.put("segs", str(seg_idx), comfyui_url=cand)
            return cand
    return endpoint_url


def _num(x) -> str:
    x = float(x)
    return str(int(x)) if x.is_integer() else f"{x:g}"


# ------------------------------------------------------------------ the storyboard

def load(path: Path, check_images: bool = True, *, normalized_times: bool = False,
         enforce_limit: bool = True) -> dict:
    return _load_script(preflight.read_script(path), path, check_images=check_images,
                        normalized_times=normalized_times, enforce_limit=enforce_limit)


def _load_script(film, path, *, check_images=True, normalized_times=False, enforce_limit: bool = True):
    if not isinstance(film, dict):
        raise FilmValidationError("film_object_invalid", field="film")
    base = path.parent
    if film.get("aspect", "9:16") not in config.SIZES:
        raise SystemExit(f"aspect 只支持 {', '.join(config.SIZES)}")
    film.setdefault("aspect", "9:16")
    if "speech" in film and not isinstance(film["speech"], str):
        film["speech"] = ""
    for c in film.get("cast") or []:
        p = Path(c["picture"]).expanduser()
        c["picture"] = str((p if p.is_absolute() else (base / p)).resolve())
        if check_images and not Path(c["picture"]).is_file():
            raise SystemExit(f"找不到 {c['name']} 的参考图：{c['picture']}")
    if film.get("board"):
        p = Path(film["board"]).expanduser()
        film["board"] = str((p if p.is_absolute() else (base / p)).resolve())
    film["shots"] = normalize_shots(film.get("shots"), strict=True, normalized_times=normalized_times,
                                    enforce_limit=enforce_limit)
    return film


def plan(shots: list[dict], max_len: int = config.MAX_SECONDS, *, enforce_limit: bool = True) -> list[dict]:
    """Segments of at most `max_len` seconds, cut at shot boundaries, about the same length each."""
    total = float(shots[-1]["end"])
    n = max(1, math.ceil(total / max_len))
    target = total / n
    segs: list[list[dict]] = [[]]
    for s in shots:
        cur = segs[-1]
        if cur:
            start = float(cur[0]["start"])
            if float(s["end"]) - start > max_len or (float(s["start"]) - start >= target - 0.01 and len(segs) < n):
                segs.append([])
        segs[-1].append(s)
    out = []
    for i, group in enumerate(segs):
        a, b = float(group[0]["start"]), float(group[-1]["end"])
        out.append({"idx": i, "start": a, "end": b, "shots": group,
                    "seconds": max(config.MIN_SECONDS, min(max_len, int(math.ceil(b - a - 0.25))))})
    if enforce_limit:
        limit_segs = config.max_segments()
        if len(out) > limit_segs:
            raise SystemExit(f"分段数不能超过 {limit_segs}（当前 {len(out)}）")
    return out


def in_shots(c: dict, shots: list[dict]) -> bool:
    """Does this character appear in these shots? Generous on purpose: an extra picture costs little, a missing one lets
    the model draw the character from words alone."""
    text = " ".join(f"{s.get('action') or ''} {s.get('line') or ''}" for s in shots)
    if any(g in text for g in GROUP_WORDS):
        return True
    return any(n and n in text for n in [c["name"], *(c.get("aliases") or [])])


def refs(film: dict, seg: dict, mode: str, *, resolve_cache: dict[str, str] | None = None) -> list[dict]:
    """The segment's pictures in <Picture N> order: board, each character sheet in it, then the frames or the previous last frame.
    Nine at most: when they run short the board goes first, then the later shots' frames."""
    all_cast = list(film.get("cast") or [])
    active_cast = [c for c in all_cast if in_shots(c, seg["shots"])] or all_cast
    groups = group_cast_by_picture(active_cast, all_cast, resolve_cache=resolve_cache)
    board = [{"kind": "board", "path": film["board"]}] if film.get("board") else []
    people = [{"kind": "cast", "path": g["path"], "cast": {**g["active"][0], "name": g["name"]},
               "active_cast": g["active"], "absent_cast": g["absent"], "all_cast": g["all"]}
              for g in groups]
    tail = []
    if mode == "shot":
        room = config.MAX_IMAGES - len(people) - len(board)
        if room < len(seg["shots"]) and board:
            board, room = [], room + 1
        tail = [{"kind": "frame", "shot": j} for j in range(min(len(seg["shots"]), max(0, room)))]
    else:
        if mode == "first":
            tail.append({"kind": "frame", "shot": 0})
        if seg["idx"] > 0:
            tail.append({"kind": "prev"})
    out = board + people + tail
    if len(out) > config.MAX_IMAGES:
        raise SystemExit(f"第 {seg['idx'] + 1} 段要 {len(out)} 张参考图，H3 最多 {config.MAX_IMAGES} 张；减少这一段的角色或将多个角色合并为一张参考图")
    return out


def _scene_tokens(scene: str) -> set[str]:
    head = re.split(r"[，,。；;\n]", scene.strip(), maxsplit=1)[0].strip().lower()
    words = set(re.findall(r"[a-z0-9]{2,}", head))
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", head))
    bigrams = {cjk[i:i + 2] for i in range(len(cjk) - 1)}
    return words | bigrams


def _is_same_scene(prev_scene: str, cur_scene: str) -> bool:
    if not prev_scene or not cur_scene:
        return False
    if prev_scene.strip() == cur_scene.strip():
        return True
    a, b = _scene_tokens(prev_scene), _scene_tokens(cur_scene)
    if not a or not b:
        return False
    overlap = len(a & b)
    return overlap >= 2 or overlap / min(len(a), len(b)) >= 0.4


def _clean_scene_text(scene: str) -> str:
    return re.sub(r"^场景(?:为|是|：|:)\s*", "", scene.strip()).rstrip("。；; ")


def compile_prompt(film: dict, seg: dict, pics: list[dict], count: int, *,
                   compositions: dict[str, dict] | None = None, shot_state_note: str | None = None,
                   scope_wearables: bool = True) -> str:
    """The segment's prompt in Chinese, written the way you would for Seedance; rewrite.py turns it into H3's format."""
    frame_pic_numbers = {p["shot"]: idx for idx, p in enumerate(pics, 1) if p["kind"] == "frame"}
    compositions = {key: value for key, value in (compositions or {}).items()
                    if key in {_frame_key(seg['idx'], p['shot']) for p in pics if p['kind'] == 'frame'}}
    v2_covered = {c['name'] for comp in compositions.values() if comp.get('version') == 2 for c in comp['characters']}
    changing = staging.changing_wearables(film) if scope_wearables else {}
    v3_looks: dict[str, str] = {}
    comp_looks: dict[str, str] = {}
    for comp in compositions.values():
        is_v3 = comp.get('version') == 3
        for ch in comp.get('characters') or []:
            if ch.get('name'):
                lk = (ch.get('locked_look') or ch.get('appearance') or '').strip().rstrip('。；; ')
                if is_v3:
                    lk = staging.stable_locked_look(lk, changing.get(ch['name'], set()))
                if lk:
                    comp_looks.setdefault(ch['name'], lk)
                    if is_v3:
                        v3_looks.setdefault(ch['name'], lk)
    aspect = film["aspect"]
    head = (f"根据下面文字分镜生成一段{seg['seconds']}秒{ORIENT[aspect]}视频，{aspect}。"
            + (f"这是一条连续短片的第{seg['idx'] + 1}段。" if count > 1 else "")
            + "没有原视频、截图或原音频，画面从这些文字和参考图来。" + (film.get("look") or "").strip())
    offset = float(seg["start"])
    lines, k = [], 0
    for p in pics:
        k += 1
        if p["kind"] == "board":
            lines.append(f"参考图片{k}是本片的角色、道具和场景参考总表，只用来统一外观，不要把总表、白底、文字标注画进画面。")
        elif p["kind"] == "cast":
            active_list = p.get("active_cast") or [p["cast"]]
            absent_list = p.get("absent_cast") or []
            all_list = p.get("all_cast") or active_list
            if len(all_list) <= 1 and len(active_list) == 1 and not absent_list:
                c = active_list[0]
                if c["name"] in v3_looks:
                    look = v3_looks[c["name"]]
                elif c["name"] in v2_covered:
                    look = ""
                else:
                    look = (c.get("look") or "").strip().rstrip("。")
                    look = staging.stable_locked_look(look, changing.get(c['name'], set()))
                lines.append(f"参考图片{k}只约束{c['name']}身份" + (f"：{look}。" if look else "。"))
            else:
                parts = []
                for c in active_list:
                    lk = comp_looks.get(c["name"]) or (c.get("look") or "").strip().rstrip("。；; ")
                    lk = staging.stable_locked_look(lk, changing.get(c['name'], set()))
                    parts.append(f"{c['name']}（{lk}）" if lk else c["name"])
                absent_clause = f"该参考图中还包含未出场的{'、'.join(c['name'] for c in absent_list)}，严禁将未出场角色画进画面。" if absent_list else ""
                lines.append(
                    f"参考图片{k}是多角色合图，本段仅约束出场角色{'、'.join(parts)}的身份与外貌，请按各自外观特征严格对号入座，切勿混淆或串脸。"
                    + absent_clause
                )
        elif p["kind"] == "frame":
            s = seg["shots"][p["shot"]]
            span = f"{_num(float(s['start']) - offset)}–{_num(float(s['end']) - offset)}秒"
            lines.append(f"参考图片{k}是第{p['shot'] + 1}个镜头（{span}）开始那一瞬的画面，也就是 [Shot {p['shot'] + 1}] 的首帧："
                         "这个镜头从这张图开始演，人物位置、服装、光线和构图照它，之后按分镜接着演。")
        else:
            first = any(x["kind"] == "frame" for x in pics)
            lines.append(f"参考图片{k}是上一段的最后一个画面：" + ("只用来保持画风、光线、场景和角色状态一致，这一段的第一个镜头从它的首帧开始。"
                                                       if first else "这一段从这个画面直接接着演，画风、光线、场景和角色状态保持一致。"))
    n = sum(len(p.get("active_cast") or [p["cast"]]) for p in pics if p["kind"] == "cast")
    if n:
        lines.append((f"只有这{n}名角色" if n > 1 else "只有这一名角色") + "，保持各自发型、五官、服饰纹样与比例。")
    if shot_state_note:
        lines.append(shot_state_note)
    out = [head, "\n".join(lines)]
    first_v3_scene = next(
        (_clean_scene_text(compositions[_frame_key(seg["idx"], j)]["scene"])
         for j in range(len(seg["shots"]))
         if (compositions.get(_frame_key(seg["idx"], j)) or {}).get("version") == 3
         and compositions[_frame_key(seg["idx"], j)].get("scene")),
        "",
    )
    if not compositions and (film.get("setting") or "").strip():
        out.append("场景与关键道具（全片统一）：" + film["setting"].strip())
    elif first_v3_scene:
        out.append(f"场景基调：{first_v3_scene}。")
    speech = film.get("speech") or ""
    shot_lines = []
    last_v3_scene = first_v3_scene
    for j, s in enumerate(seg["shots"]):
        composition = compositions.get(_frame_key(seg["idx"], j))
        cam = (s.get("camera") or "").strip().strip("【】")
        frame_num = frame_pic_numbers.get(j)
        frame_anchor = (f"从参考图片{frame_num}开始。" if j == 0 else f"切至参考图片{frame_num}。") if frame_num else ""
        if composition and composition.get("version") == 3:
            comp_cam = composition["camera"].strip().strip("【】").rstrip("。；; ")
            cam_label = cam or comp_cam
            cur_scene = _clean_scene_text(composition.get("scene") or "")
            scene_cut = ""
            if cur_scene and last_v3_scene and not _is_same_scene(last_v3_scene, cur_scene):
                scene_cut = f"场景切换为：{cur_scene}。"
            if cur_scene:
                last_v3_scene = cur_scene
            act = (s.get("action") or "").strip().rstrip("。；; ")
            text = (f"{_num(float(s['start']) - offset)}–{_num(float(s['end']) - offset)}秒："
                    + (f"【{cam_label}】" if cam_label else "")
                    + frame_anchor + scene_cut + f"动作过程：{act}。")
        else:
            text = (f"{_num(float(s['start']) - offset)}–{_num(float(s['end']) - offset)}秒："
                    + (f"【{cam}】" if cam else "")
                    + (staging.render_motion(composition) if composition
                       else frame_anchor + (s.get("action") or "").strip().rstrip("。"))
                    + "。")
        if compositions and not composition and (film.get("setting") or "").strip():
            text += "场景参考：" + film["setting"].strip()
        if speech and (s.get("line") or "").strip():
            text += "台词：" + s["line"].strip()
        shot_lines.append(text)
    out.append("分镜：\n" + "\n".join(shot_lines))
    out.append(RULES)
    if speech and any((s.get("line") or "").strip() for s in seg["shots"]):
        out.append(f"声音：角色只说上面写出的{LANG.get(speech, speech)}台词，口型对上；其余只有动作音效和环境声；不要背景音乐、旁白、唱歌、字幕和水印。")
    else:
        out.append("声音：这一段没有台词，角色不说话；只有动作音效和环境声；不要背景音乐、旁白、唱歌、字幕和水印。情绪只用表情和肢体表现，无说话口型。")
    return "\n".join(out)


# ------------------------------------------------------------------ the run

def validated_job_dir(path: Path) -> Path:
    normalized = control._normalize_platform_root_alias(path)
    if control._has_symlink_ancestor(path) or control.is_reparse_or_symlink(normalized):
        raise OSError(f"Unsafe job directory: {path}")
    return normalized


def accepted_task_saved(state_file: Path, task, *, kind=None, key=None) -> bool:
    saved, bad = control.safe_read_state_json(state_file, require_dict=True)
    if bad:
        # A read error cannot establish that rolling back a paid ID is safe.
        return True
    record = saved or {}
    if kind is not None:
        records = record.get(kind)
        record = records.get(key) if isinstance(records, dict) else None
    return isinstance(record, dict) and record.get("task") == task


class Job:
    def __init__(self, path: Path):
        self.dir = validated_job_dir(path)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.file = self.dir / "state.json"
        state, bad = control.safe_read_state_json(self.file, require_dict=True)
        if bad:
            raise OSError(f"Unreadable state: {self.file}")
        self.state = state if state is not None else {"frames": {}, "segs": {}}
        self.lock = threading.RLock()
        self.preflight_override = None

    def save(self, *, durable=False):
        with self.lock:
            text = json.dumps(self.state, ensure_ascii=False, indent=1)
            max_bytes = control.effective_state_json_max_bytes()
            if len(text.encode("utf-8")) > max_bytes:
                raise OSError(f"State file exceeds {max_bytes} bytes: {self.file}")
            control.atomic_write_text_safe(self.file, text)
            if durable:
                control.fsync_directory(self.dir)

    def put(self, kind: str, key: str, *, durable=False, **rec):
        with self.lock:
            records = self.state[kind]
            existed = key in records
            previous = records.get(key, {})
            records[key] = {**previous, **rec}
            try:
                if durable:
                    self.save(durable=True)
                else:
                    self.save()
            except BaseException:
                if existed:
                    records[key] = previous
                else:
                    del records[key]
                raise

    def log(self, *parts):
        line = time.strftime("%H:%M:%S") + " " + " ".join(str(p) for p in parts)
        print(line, flush=True)
        with (self.dir / "run.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _frame_key(i: int, j: int) -> str:
    return f"s{i + 1}-{j + 1}"


def frame_reference_paths(film: dict, shot: dict, record: dict, *, resolve_cache: dict[str, str] | None = None) -> list[str]:
    if "character_reference_paths" in record:
        characters = deduplicate_paths(record["character_reference_paths"], resolve_cache=resolve_cache)
    else:
        active = [c for c in film.get("cast") or [] if in_shots(c, [shot])]
        characters = [g["path"] for g in group_cast_by_picture(active, film.get("cast") or [], resolve_cache=resolve_cache)]
    return ([film["board"]] if film.get("board") else []) + characters


def reference_version(paths, *, metadata=None) -> str:
    sources = []
    metadata = {} if metadata is None else metadata
    for source in paths:
        key = str(source)
        if key not in metadata:
            path = Path(source)
            try:
                st = path.stat()
            except OSError:
                st = None
            regular = st if st is not None and stat.S_ISREG(st.st_mode) else None
            metadata[key] = (str(path.resolve()), (regular.st_mtime_ns, regular.st_size) if regular else None)
        sources.append(metadata[key])
    return hashlib.sha256(json.dumps(sources, ensure_ascii=False).encode()).hexdigest()


def frame_reference_versions(film: dict, segs: list[dict], records: dict, *, resolve_cache: dict[str, str] | None = None) -> dict[str, str]:
    metadata = {}
    cache = {} if resolve_cache is None else resolve_cache
    return {_frame_key(s['idx'], j): reference_version(
                frame_reference_paths(film, shot, records.get(_frame_key(s['idx'], j)) if isinstance(records.get(_frame_key(s['idx'], j)), dict) else {}, resolve_cache=cache),
                metadata=metadata)
            for s in segs for j, shot in enumerate(s['shots'])}


def saved_compositions(records: dict, *, reference_versions: dict[str, str]) -> dict[str, dict]:
    return {key: rec['composition'] for key, rec in records.items()
            if isinstance(rec, dict)
            and staging.is_structured(rec.get('composition'))
            and isinstance(rec.get('prompt'), str) and rec['prompt'].strip()
            and rec.get('composition_prompt') == rec['prompt']
            and rec.get('composition_reference_version')
            and rec['composition_reference_version'] == reference_versions.get(key)}


def _prefer_error(current: BaseException | None, incoming: BaseException) -> BaseException | None:
    if isinstance(incoming, (CancelledError, comfy.DispatchAbortedError)):
        return current
    if current is None or (isinstance(current, control.JobPaused) and not isinstance(incoming, control.JobPaused)):
        return incoming
    return current


def _sticky_pause(check, paused: threading.Event):
    lock = threading.Lock()

    def is_paused():
        with lock:
            if not paused.is_set() and check is not None and check():
                paused.set()
            return paused.is_set()

    return is_paused


def _published_frame(path: Path) -> bool:
    return frames.is_valid_image(path)


_FRAME_BILLING_FIELDS = ("cny", "billing_complete")
_SEGMENT_BILLING_FIELDS = (*_FRAME_BILLING_FIELDS, "coins", "run_s")


def has_prior_billing(record: dict) -> bool:
    return any(f"prior_{field}" in record for field in _SEGMENT_BILLING_FIELDS)


def clear_prior_billing(record: dict) -> None:
    for field in _SEGMENT_BILLING_FIELDS:
        record.pop(f"prior_{field}", None)


def collapse_prior_billing(record: dict, *, segment: bool = False, distinct: bool = False,
                           has_output: bool = False) -> None:
    """Collapse stashed totals, or add the independent charge of a pending frame edit."""
    if not has_prior_billing(record):
        return
    if record.get("cny") is None and (has_output or record.get("file") or record.get("downloaded")):
        record["billing_complete"] = False
    fields = ("cny", "coins", "run_s") if segment else ("cny",)
    for field in fields:
        raw_prior = record.get(f"prior_{field}")
        prior = frames.finite_nonnegative_number(raw_prior)
        if raw_prior is not None and prior is None:
            record["billing_complete"] = False
        elif prior is not None:
            if record.get(field) is None:
                record[field] = prior
            elif distinct:
                current = frames.finite_nonnegative_number(record[field])
                if current is None:
                    record[field] = prior
                    record["billing_complete"] = False
                else:
                    combined = frames.finite_nonnegative_number(current + prior)
                    if combined is None:
                        record["billing_complete"] = False
                    else:
                        record[field] = round(combined, 4 if field == "cny" else 2) if field != "coins" else combined
    if "prior_billing_complete" in record and record["prior_billing_complete"] is not True:
        record["billing_complete"] = False
    clear_prior_billing(record)


def _stash_billing(record: dict, *, segment: bool = False) -> dict:
    fields = _SEGMENT_BILLING_FIELDS if segment else _FRAME_BILLING_FIELDS
    if not (record.get("file") or record.get("downloaded") or record.get("revision")
            or record.get("billing_complete", True) is not True
            or any(record.get(field) is not None for field in fields if field != "billing_complete")
            or has_prior_billing(record)):
        return {}
    # Legacy outputs without a recorded charge already have incomplete billing.
    prior_complete = (record.get("prior_billing_complete", True) is True
                      and record.get("billing_complete", True) is True
                      and (not (record.get("file") or record.get("downloaded"))
                           or frames.finite_nonnegative_number(record.get("cny")) is not None))
    pending = record.get("unconfirmed_billing")
    edit_billing = {"edit_revision": pending["edit_revision"]} if isinstance(pending, dict) and "edit_revision" in pending else None
    return {
        **{f"prior_{field}": record.get(f"prior_{field}", record.get(field, True if field == "billing_complete" else None))
           for field in fields},
        "file": None, "revision": None, "billed_task": None,
        "prior_billing_complete": prior_complete,
        **({"unconfirmed_billing": edit_billing} if "unconfirmed_billing" in record else {}),
        **({"billing_complete": False} if prior_complete is False else {}),
    }


def accumulate_billing(previous: dict, incoming: dict, *, segment: bool = False) -> dict:
    """Combine known charges and carry forward any incomplete billing."""
    fields = ("cny", "coins", "run_s") if segment else ("cny",)
    totals = {}
    complete = True
    for field in fields:
        values = [frames.finite_nonnegative_number(record.get(field)) for record in (previous, incoming)]
        known = [value for value in values if value is not None]
        total = frames.finite_nonnegative_number(sum(known)) if known else None
        totals[field] = round(total, 4 if field == "cny" else 2) if total is not None and len(known) == 2 and field != "coins" else total
        if field == "cny":
            complete = (not known or total is not None) and all(
                record.get("billing_complete", True) is True
                and (value is not None or not (record.get("cny") is not None or record.get("file") or record.get("downloaded")))
                for record, value in zip((previous, incoming), values)
            )
    return {**totals, "billing_complete": complete}


def _settled_billing(record: dict, incoming: dict, task, *, resumed: bool, segment: bool = False,
                     has_output: bool = False) -> dict:
    fields = _SEGMENT_BILLING_FIELDS if segment else _FRAME_BILLING_FIELDS
    downloaded = video_download_recorded(record)
    current_cny = frames.finite_nonnegative_number(record.get("cny"))
    incoming_cny = frames.finite_nonnegative_number(incoming.get("cny"))
    pending = record.get("unconfirmed_billing")
    pending_for_task = isinstance(pending, dict) and task and pending.get("task") == task
    same_task = bool(task and (record.get("billed_task") == task or (
        resumed and downloaded and record.get("billed_task") is None and not has_prior_billing(record)
        and not pending_for_task and current_cny is not None
    )))
    previous = {field: record.get(field) for field in fields if field in record}
    previous.update({f"prior_{field}": record[f"prior_{field}"] for field in fields if f"prior_{field}" in record})
    previous["file"] = record.get("file")
    if resumed and task and not downloaded and not has_prior_billing(record) and not record.get("revision"):
        previous["file"] = None
    collapse_prior_billing(previous, segment=segment, has_output=has_output or bool(record.get("downloaded")))
    metrics = ("coins", "run_s") if segment else ()
    has_cny = "cny" in incoming
    incoming = dict(incoming)
    partial = pending.get("partial") if pending_for_task else None
    prior_base = pending.get("prior") if pending_for_task else None
    if isinstance(partial, dict):
        if incoming_cny is None or not isinstance(prior_base, dict):
            return {
                **{field: previous.get(field) for field in ("cny", *metrics)},
                "billing_complete": False,
                "billed_task": task,
                "unconfirmed_billing": pending,
            }
        previous = {**prior_base, "billing_complete": pending.get("prior_complete") is True}
        incoming = {**partial, **{field: value for field, value in incoming.items() if value is not None}}
        for field in metrics:
            if pending.get(field) is True:
                incoming.pop(field, None)
        partial_cny = frames.finite_nonnegative_number(partial.get("cny"))
        if incoming.get("billing_complete", True) is not True and partial_cny is not None and incoming_cny < partial_cny:
            incoming["cny"] = partial_cny
    elif pending_for_task:
        # Retain the prior ledger's completeness and any provider metrics counted
        # while CNY was still unknown, so a later poll can fill only missing values.
        previous["file"] = None
        if incoming_cny is not None:
            previous["billing_complete"] = pending.get("prior_complete") is True
        else:
            incoming["billing_complete"] = False
        for field in metrics:
            if pending.get(field) is True:
                incoming.pop(field, None)
    elif same_task and current_cny is None and incoming_cny is not None:
        # Older versions stamped the task ID even when no charge was known.
        if not has_prior_billing(record):
            previous.update(file=None, billing_complete=True)
        for field in metrics:
            if frames.finite_nonnegative_number(previous.get(field)) is not None:
                incoming.pop(field, None)
    elif same_task:
        incoming = {field: incoming.get(field) for field in metrics
                    if frames.finite_nonnegative_number(previous.get(field)) is None}
    result = accumulate_billing(previous, incoming, segment=segment)
    result["billed_task"] = task if task and (incoming_cny is not None or (same_task and current_cny is not None)) else None
    if segment and task and (not (same_task and current_cny is not None) or pending_for_task) and incoming_cny is not None and (
        incoming.get("billing_complete", True) is not True
    ):
        result["unconfirmed_billing"] = {
            "task": task,
            "prior_complete": accumulate_billing(previous, {}, segment=True)["billing_complete"],
            "prior": {field: previous.get(field) for field in ("cny", *metrics)},
            "partial": {field: incoming.get(field) for field in ("cny", *metrics)},
            **{field: True for field in metrics if (pending_for_task and pending.get(field) is True)
               or (same_task and current_cny is None and frames.finite_nonnegative_number(previous.get(field)) is not None)},
        }
    elif task and not (same_task and current_cny is not None) and incoming_cny is None and (
        has_cny or pending_for_task
    ):
        result["unconfirmed_billing"] = {
            "task": task,
            "prior_complete": (pending.get("prior_complete") is True if pending_for_task else
                               accumulate_billing(previous, {}, segment=segment)["billing_complete"]),
            **{field: bool((pending_for_task and pending.get(field) is True)
                           or (same_task and frames.finite_nonnegative_number(previous.get(field)) is not None)
                           or frames.finite_nonnegative_number(incoming.get(field)) is not None) for field in metrics},
        }
    elif "unconfirmed_billing" in record:
        result["unconfirmed_billing"] = None
    if isinstance(pending, dict) and "edit_revision" in pending:
        result["unconfirmed_billing"] = {
            **(result.get("unconfirmed_billing") or {}), "edit_revision": pending["edit_revision"],
        }
    return result


def stage_frames(job: Job, film: dict, segs: list[dict], pics: dict, *, resume_tasks: bool = False,
                 optimize_storyboard: bool = True, should_pause=None, drain_only: bool = False):
    """Plan in shot order, save before dispatch, and collect every independent drawing."""
    drain_only = _is_drain_only(drain_only)
    (job.dir / "frames").mkdir(exist_ok=True)
    pause_check = control.make_pause_checker(job.dir, should_pause)
    wanted = [(i, p['shot']) for i, seg in enumerate(segs) for p in pics[i] if p['kind'] == 'frame']
    wanted_set = set(wanted)
    with job.lock:
        frames_snapshot = copy.deepcopy(job.state['frames'])
    versions = frame_reference_versions(film, segs, frames_snapshot)
    effective = saved_compositions(frames_snapshot, reference_versions=versions)
    changing = staging.changing_wearables(film)
    known_scenes, locked_looks, previous, previous_key = {}, {}, None, None

    def frame_has_output(key):
        try:
            return control.require_nonempty_regular_file(job.dir, f"frames/{key}.png")
        except OSError:
            return True

    def failure(key, exc):
        reason = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, frames.ContentPolicyError):
            with job.lock:
                records = job.state["frames"]
                previous = records.get(key)
                current = dict(previous or {})
                collapse_prior_billing(current, has_output=frame_has_output(key))
                current.update(error=reason, moderation_error=exc.reason)
                records[key] = current
                try:
                    job.save(durable=True)
                except BaseException:
                    if previous is None:
                        del records[key]
                    else:
                        records[key] = previous
                    raise
        else:
            job.put('frames', key, durable=True, error=reason, moderation_error=None)
        job.log('frame failed', key, reason)

    worker_paused = threading.Event()
    pause_check = _sticky_pause(pause_check or (lambda: control.should_pause(job.dir)), worker_paused)

    def draw(key, text, references, task):
        out = job.dir / 'frames' / f'{key}.png'
        if not task and (drain_only or pause_check()):
            return
        try:
            # Manual edits publish from inputs/frame-<revision>.png and retain the
            # previous file in state while their task is pending.
            rec = frames_snapshot.get(key) or {}
            had_prior = has_prior_billing(rec)
            published = task and not rec.get('file') and _published_frame(out)
            draw_options = {"published": True, "verified_publication": False} if published else {}
            stashed = {"file": None, **_stash_billing(rec)} if not task else {}
            settled_cny = None

            def settle(cny, *, failed=False):
                nonlocal settled_cny
                settled_cny = frames.finite_nonnegative_number(cny)
                with job.lock:
                    current = job.state["frames"][key]
                    accepted = current.get("task")
                    if not accepted:
                        return
                    probe_error = None
                    try:
                        has_live_frame = control.require_nonempty_regular_file(job.dir, out.relative_to(job.dir))
                    except OSError as exc:
                        has_live_frame = True
                        probe_error = exc
                    billing = _settled_billing(
                        current, {"cny": settled_cny, "billing_complete": settled_cny is not None},
                        accepted, resumed=bool(task),
                    )
                    if not has_live_frame:
                        current["file"] = None
                    if probe_error is not None or (
                        failed and (has_live_frame or rec.get("file"))
                        and frames.finite_nonnegative_number(rec.get("cny")) is None
                    ):
                        billing["billing_complete"] = False
                        if isinstance(billing.get("unconfirmed_billing"), dict):
                            billing["unconfirmed_billing"]["prior_complete"] = False
                    current.update(billing)
                    clear_prior_billing(current)
                    if probe_error is not None:
                        raise probe_error
                    job.save(durable=True)

            def record_draw(**updates):
                if updates.get("task_failed"):
                    with job.lock:
                        current = job.state["frames"].setdefault(key, {})
                        has_live_frame = frame_has_output(key)
                        collapse_prior_billing(current, has_output=has_live_frame)
                        failed_task = current.get("task")
                        if settled_cny is not None and failed_task and current.get("billed_task") != failed_task:
                            frame_rel = f"frames/{key}.png"
                            previous = current
                            if not current.get("file"):
                                if has_live_frame:
                                    previous = {**current, "file": frame_rel}
                                else:
                                    current["file"] = None
                            current.update(accumulate_billing(previous, {"cny": settled_cny}), billed_task=failed_task)
                        current.update(updates)
                        job.save(durable=True)
                    return
                if updates.get("task") and not task:
                    with job.lock:
                        records = job.state["frames"]
                        previous = records.get(key)
                        records[key] = {**(previous or {}), **stashed, "error": None, **updates}
                        try:
                            job.save(durable=True)
                        except BaseException:
                            if not accepted_task_saved(job.file, updates["task"], kind="frames", key=key):
                                if previous is None:
                                    records.pop(key, None)
                                else:
                                    records[key] = previous
                            try:
                                print(f"Accepted task {updates['task']} for frame {key}; state save failed", file=sys.stderr)
                            except OSError:
                                pass
                            raise
                    return
                elif updates.get("submission_unknown") is True:
                    with job.lock:
                        frame_records = job.state["frames"]
                        previous = frame_records.get(key)
                        frame_records[key] = {**(previous or {}), **stashed, **updates}
                        try:
                            job.save(durable=True)
                        except BaseException:
                            if previous is None:
                                del frame_records[key]
                            else:
                                frame_records[key] = previous
                            raise
                    return
                elif stashed and updates.get("submission_unknown") is False:
                    with job.lock:
                        current = job.state["frames"][key]
                        for field in stashed:
                            if field in rec:
                                current[field] = rec[field]
                            else:
                                current.pop(field, None)
                        current.update(updates)
                        job.save(durable=True)
                    return
                job.put("frames", key, durable=True, **updates)

            with control.admission_scope(pause_check if not task else None):
                cny = frames.draw(text, references, film['aspect'], out, record=record_draw, task=task, settle=settle, **draw_options)
            if not control.has_nonempty_regular_file(job.dir, out.relative_to(job.dir)):
                raise RuntimeError(message('frame_output_missing', path=out))
            with job.lock:
                current = job.state["frames"][key]
                billing = _settled_billing(current, {"cny": cny if cny is not None else settled_cny,
                                                    "billing_complete": cny is not None},
                                           current.get("task") or task, resumed=bool(task))
                if cny is None and (current.get("billed_task") != (current.get("task") or task)
                                    or frames.finite_nonnegative_number(current.get("cny")) is None):
                    billing["billing_complete"] = False
                if not task or had_prior or has_prior_billing(current):
                    current["revision"] = None
                clear_prior_billing(current)
                current.update(file=str(out), error=None, moderation_error=None, **billing)
                job.save(durable=True)
            cny = billing["cny"]
            job.log('frame', key, f'¥{cny:.3f}' if billing["billing_complete"] and cny is not None else '—')
        except control.JobPaused:
            worker_paused.set()
            return
        except config.MissingConfiguration as exc:
            if not drain_only:
                raise
            failure(key, exc)
        except Exception as exc:
            try:
                failure(key, exc)
            except OSError as save_error:
                if isinstance(exc, OSError):
                    raise exc from save_error
                raise

    futures = []
    scheduled_keys: set[str] = set()
    paused = False
    with ThreadPoolExecutor(4) as pool:
        # Pass 1: schedule all pre-existing accepted tasks before admitting fresh shots so Pause never strands paid work.
        for i, segment in enumerate(segs):
            for j, shot in enumerate(segment['shots']):
                if (i, j) not in wanted_set:
                    continue
                key = _frame_key(i, j)
                rec = frames_snapshot.get(key) or {}
                out = job.dir / 'frames' / f'{key}.png'
                if not rec.get('task') or rec.get('task_failed') or rec.get('moderation_error'):
                    continue
                try:
                    has_live_frame = control.require_nonempty_regular_file(job.dir, out.relative_to(job.dir))
                except OSError as exc:
                    try:
                        failure(key, exc)
                    except OSError as save_error:
                        raise exc from save_error
                    scheduled_keys.add(key)
                    continue
                if has_live_frame and not frames.task_pending(rec):
                    continue
                if (rec.get('error') or rec.get('moderation_error')) and not (resume_tasks and frames.task_pending(rec)):
                    continue
                who = [c for c in film.get('cast') or [] if in_shots(c, [shot])]
                references = rec.get('reference_paths', frame_reference_paths(film, shot, rec))
                text = rec.get('prompt') or frames.prompt(film, shot, who, bool(film.get('board')), rec.get('composition'))
                scheduled_keys.add(key)
                futures.append(pool.submit(draw, key, text, references, rec.get('task')))

        # Pass 2: walk shots in order against frames_snapshot for continuity, skipping scheduled_keys.
        for i, segment in enumerate(segs):
            for j, shot in enumerate(segment['shots']):
                key = _frame_key(i, j)
                rec = frames_snapshot.get(key) or {}
                saved = effective.get(key)
                composition = staging.scope_wearable_look(saved, film, shot, changing)
                out = job.dir / 'frames' / f'{key}.png'
                skip = key in scheduled_keys or (i, j) not in wanted_set
                if not skip:
                    try:
                        has_live_frame = control.require_nonempty_regular_file(job.dir, out.relative_to(job.dir))
                    except OSError as exc:
                        try:
                            failure(key, exc)
                        except OSError as save_error:
                            raise exc from save_error
                        scheduled_keys.add(key)
                        continue
                    pending = frames.task_pending(rec)
                    skip = (has_live_frame and not pending) or (
                        (rec.get('error') or rec.get('moderation_error')) and not (resume_tasks and pending))
                if not skip:
                    if drain_only or pause_check():
                        if not drain_only:
                            worker_paused.set()
                        paused = True
                        break
                    who = [c for c in film.get('cast') or [] if in_shots(c, [shot])]
                    references = frame_reference_paths(film, shot, rec)
                    try:
                        control.check_pause(job.dir, should_pause=pause_check)
                        if rec.get('submission_unknown') and not rec.get('task'):
                            raise RuntimeError(message('frame_submission_unknown', path=job.file))
                        if rec.get('task'):
                            text = rec.get('prompt') or frames.prompt(film, shot, who, bool(film.get('board')), rec.get('composition'))
                            references = rec.get('reference_paths', references)
                        elif rec.get('prompt') or rec.get('composition'):
                            references = rec.get('reference_paths', references)
                            if composition != saved:
                                text = frames.prompt(film, shot, who, bool(film.get('board')), composition)
                                job.put('frames', key, composition=composition, prompt=text, composition_prompt=text)
                            else:
                                text = rec.get('prompt') or frames.prompt(film, shot, who, bool(film.get('board')), rec.get('composition'))
                            job.log('staging cache', key, 'source', previous_key)
                        elif not optimize_storyboard:
                            composition = None
                            text = frames.prompt(film, shot, who, bool(film.get('board')), None)
                            job.put('frames', key, composition=None, prompt=text, reference_paths=references)
                        else:
                            job.log('staging plan', key, 'source', previous_key)
                            try:
                                with control.admission_scope(pause_check):
                                    control.check_pause(job.dir, should_pause=pause_check)
                                    planned = frames.describe_composition(
                                        film, shot,
                                        previous_composition=copy.deepcopy(previous),
                                        known_scenes=copy.deepcopy(known_scenes),
                                        locked_looks=dict(locked_looks),
                                    )
                                composition = staging.validate_composition(planned, film, shot, known_scenes)
                                composition = staging.scope_wearable_look(composition, film, shot, changing)
                                if composition.get('version') == 3:
                                    for ch in composition.get('characters') or []:
                                        if ch['name'] in locked_looks:
                                            ch['locked_look'] = locked_looks[ch['name']]
                                        else:
                                            locked_looks[ch['name']] = ch['locked_look']
                                text = frames.prompt(film, shot, who, bool(film.get('board')), composition)
                                job.put('frames', key, composition=composition, prompt=text, composition_prompt=text,
                                        composition_reference_version=versions[key], reference_paths=references)
                            except frames.CompositionFormatError as exc:
                                composition = None
                                job.log('staging fallback', key, message('frame_composition_fallback', frame_key=key, detail=str(exc)))
                                text = frames.prompt(film, shot, who, bool(film.get('board')), None)
                                job.put('frames', key, composition=None, prompt=text, reference_paths=references)
                        control.check_pause(job.dir, should_pause=pause_check)
                        futures.append(pool.submit(draw, key, text, references, rec.get('task')))
                    except control.JobPaused:
                        worker_paused.set()
                        paused = True
                        break
                    except Exception as exc:
                        if isinstance(exc, http.HTTPResponseError) and exc.status_code in frames.FATAL_COMPOSITION_STATUSES and not rec.get('task') and not rec.get('submission_unknown'):
                            for future in futures:
                                future.result()
                            raise
                        if isinstance(exc, http.TransportError) and not rec.get('task') and not rec.get('submission_unknown'):
                            for future in futures:
                                future.result()
                            try:
                                model_name = config.llm_settings()['composition_model']
                            except ValueError:
                                model_name = 'invalid-provider'
                            err = http.TransportError(message('staging_plan_network_failed', frame_key=key,
                                                              model=model_name, detail=str(exc)))
                            job.log('staging abort', key, str(err))
                            raise err from exc
                        try:
                            model_name = config.llm_settings()['composition_model']
                        except ValueError:
                            model_name = 'invalid-provider'
                        is_policy = isinstance(exc, frames.ContentPolicyError)
                        contextual = (exc if is_policy or rec.get('task') or rec.get('submission_unknown')
                                      else RuntimeError(message('staging_plan_failed', frame_key=key, model=model_name,
                                                                path=job.file, detail=str(exc))))
                        extra = {} if rec.get('prompt') else {'prompt': frames.prompt(film, shot, who, bool(film.get('board')))}
                        if is_policy:
                            job.put('frames', key, **extra, error=str(contextual), moderation_error=exc.reason)
                        else:
                            job.put('frames', key, **extra, error=f"{type(contextual).__name__}: {contextual}")
                        job.log('frame failed', key, f"{type(contextual).__name__}: {contextual}")
                        composition = None
                if composition:
                    if composition.get('version') == 2:
                        known_scenes[composition['scene_id']] = {k: copy.deepcopy(composition[k]) for k in ('world_frame', 'fixed_objects')}
                    elif composition.get('version') == 3:
                        for ch in composition.get('characters') or []:
                            if ch.get('name') and ch.get('locked_look'):
                                locked_looks.setdefault(ch['name'], ch['locked_look'])
                    previous, previous_key = composition, key
            if paused:
                break
        for future in futures:
            future.result()
    incomplete = [
        _frame_key(i, j) for i, j in wanted
        if not control.has_nonempty_regular_file(job.dir, f'frames/{_frame_key(i, j)}.png')
        or frames.task_pending(job.state['frames'].get(_frame_key(i, j), {}))
    ]
    if (paused or pause_check()) and incomplete:
        raise control.JobPaused(control_path=control.control_file(job.dir))
    if drain_only and any(
        not control.has_nonempty_regular_file(job.dir, f'frames/{_frame_key(i, j)}.png')
        and not job.state['frames'].get(_frame_key(i, j), {}).get('error')
        and not job.state['frames'].get(_frame_key(i, j), {}).get('moderation_error')
        for i, j in wanted
    ):
        raise control.JobPaused(control_path=control.control_file(job.dir))
    failures = [_frame_key(i, j) for i, j in wanted
                if job.state['frames'].get(_frame_key(i, j), {}).get('error')
                or job.state['frames'].get(_frame_key(i, j), {}).get('moderation_error')
                or not control.has_nonempty_regular_file(job.dir, f'frames/{_frame_key(i, j)}.png')]
    job.state['frame_failures'] = failures
    job.save()
    return failures


def segment_prompt_text(record: dict, automatic: str) -> str:
    override = record.get('prompt_override') or {}
    return override.get('text', automatic) if override.get('format') == 'source' else automatic


def cached_segment_source(record, source, reference, n_pictures, *, legacy_source):
    """Return the source paired with a reusable cached rewrite, including pre-wearable jobs."""
    saved, h3 = record.get('zh'), record.get('h3')
    if not saved or not h3 or record.get('h3_source', saved) != saved:
        return None
    if record.get('h3_reference_version') and record['h3_reference_version'] != reference:
        return None
    if saved != source and (record.get('prompt_override') or saved != legacy_source()):
        return None
    if 'subject_definitions:' in h3 and rewrite.cached_problems(h3, n_pictures):
        return None
    return saved


def segment_resume_prompt(record, script, segment, pictures, count, compositions, reference):
    source = segment_prompt_text(record, compile_prompt(script, segment, pictures, count, compositions=compositions))
    cached = cached_segment_source(record, source, reference, len(pictures), legacy_source=lambda: compile_prompt(
        script, segment, pictures, count, compositions=compositions, scope_wearables=False))
    return cached or source, cached is not None


def frozen_segment(record: dict) -> bool:
    return bool(record.get('task') or record.get('submission_unknown') or record.get('terminal_failed')
                or record.get('attempt_blocked')
                or (record.get('file') and video_download_recorded(record)))


def stage_prompts(job: Job, film: dict, segs: list[dict], pics: dict, *, should_pause=None):
    (job.dir / 'prompts').mkdir(exist_ok=True)
    pause_check = control.make_pause_checker(job.dir, should_pause)
    compositions = saved_compositions(job.state['frames'], reference_versions=frame_reference_versions(film, segs, job.state['frames']))

    def one(seg):
        i = seg['idx']
        rec = job.state['segs'].get(str(i)) or {}
        if frozen_segment(rec):
            return
        if (rec.get('prompt_override') or {}).get('format') == 'h3':
            issues = rewrite.problems(rec.get('h3') or '', len(pics[i]))
            if issues:
                detail = '; '.join(issues)
                job.put('segs', str(i), error=f"RewriteError: {detail}")
                raise rewrite.RewriteError(detail)
            (job.dir / 'prompts' / f'seg{i + 1}.zh.txt').write_text(rec.get('zh') or '', encoding='utf-8')
            (job.dir / 'prompts' / f'seg{i + 1}.h3.txt').write_text(rec.get('h3') or '', encoding='utf-8')
            return
        paths = _picture_paths(job, seg, pics[i])
        reference = reference_version(paths) if all(path.is_file() for path in paths) else None
        zh, cached = segment_resume_prompt(rec, film, seg, pics[i], len(segs), compositions, reference)
        if cached:
            (job.dir / 'prompts' / f'seg{i + 1}.zh.txt').write_text(zh, encoding='utf-8')
            (job.dir / 'prompts' / f'seg{i + 1}.h3.txt').write_text(rec['h3'], encoding='utf-8')
            if 'unapplied_edit' in rec:
                with job.lock:
                    job.state['segs'][str(i)].pop('unapplied_edit', None)
                    job.save()
            return
        control.check_pause(job.dir, should_pause=pause_check)
        try:
            with control.admission_scope(pause_check):
                h3 = rewrite.rewrite(zh, len(pics[i]), seg['seconds'], film['aspect'])
        except control.JobPaused:
            raise
        except Exception as exc:
            (job.dir / 'prompts' / f'seg{i + 1}.zh.txt').write_text(zh, encoding='utf-8')
            (job.dir / 'prompts' / f'seg{i + 1}.h3.txt').unlink(missing_ok=True)
            job.put('segs', str(i), zh=zh, h3=None, h3_source=None, error=f"{type(exc).__name__}: {exc}")
            raise
        (job.dir / 'prompts' / f'seg{i + 1}.zh.txt').write_text(zh, encoding='utf-8')
        (job.dir / 'prompts' / f'seg{i + 1}.h3.txt').write_text(h3, encoding='utf-8')
        with job.lock:
            cur = job.state['segs'].setdefault(str(i), {})
            cur.pop('unapplied_edit', None)
            cur.update(zh=zh, h3=h3, h3_source=zh, h3_reference_version=reference, error=None)
            job.save()
        job.log('prompt', f'seg{i + 1}', f'{len(pics[i])} pictures')
    abort = threading.Event()
    def run_one(seg):
        if abort.is_set():
            return
        try:
            one(seg)
        except BaseException:
            abort.set()
            raise
    pool = ThreadPoolExecutor(3)
    first_error: BaseException | None = None
    try:
        futures = [pool.submit(run_one, seg) for seg in segs]
        for future in futures:
            try:
                future.result()
            except BaseException as exc:
                first_error = _prefer_error(first_error, exc)
                abort.set()
                for pending_future in futures:
                    pending_future.cancel()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if first_error is not None:
        raise first_error
    if pause_check is not None and pause_check():
        missing_h3 = any(
            not frozen_segment(job.state['segs'].get(str(seg['idx'])) or {})
            and not (job.state['segs'].get(str(seg['idx'])) or {}).get('h3')
            for seg in segs
        )
        if missing_h3:
            raise control.JobPaused(control_path=control.control_file(job.dir))


def picture_paths(output_dir: Path, seg: dict, pics: list[dict]) -> list[Path]:
    out = []
    for p in pics:
        if p["kind"] in ("board", "cast"):
            out.append(Path(p["path"]))
        elif p["kind"] == "frame":
            out.append(output_dir / "frames" / f"{_frame_key(seg['idx'], p['shot'])}.png")
        else:
            out.append(output_dir / "clips" / f"seg{seg['idx']}-last.jpg")
    return out


def _picture_paths(job: Job, seg: dict, pics: list[dict]) -> list[Path]:
    return picture_paths(job.dir, seg, pics)


def gen_segment(
    job: Job,
    film: dict,
    seg: dict,
    pics: list[dict],
    *,
    reference_paths: list[Path] | None = None,
    node_pool: comfy.ComfyNodePool | None = None,
    abort: threading.Event | None = None,
    control_dir: Path | None = None,
    should_pause=None,
    retry_download: bool = False,
) -> dict:
    try:
        return _generate_segment(
            job, film, seg, pics,
            reference_paths=reference_paths, node_pool=node_pool, abort=abort,
            control_dir=control_dir, should_pause=should_pause, retry_download=retry_download,
        )
    except (comfy.DispatchAbortedError, control.JobPaused):
        raise
    except (Exception, SystemExit) as exc:
        if isinstance(exc, config.MissingConfiguration) and _is_drain_only():
            job.put('segs', str(seg['idx']), error=str(exc))
            job.log('failed', f"seg{seg['idx'] + 1}", str(exc))
            raise control.JobPaused(control_path=control.control_file(control_dir or job.dir)) from exc
        rec = job.state['segs'].get(str(seg['idx']), {})
        if not rec.get('terminal_failed'):
            job.put('segs', str(seg['idx']), error=message('segment_generation_failed', number=seg['idx'] + 1,
                    phase=rec.get('phase', 'prepare'), error_type=type(exc).__name__), error_code='SEGMENT_GENERATION_FAILED')
        raise


def _video_provider_name(rec: dict | None = None) -> str:
    if rec and (rec.get("task") or rec.get("submission_unknown")):
        return str(rec.get("provider") or "runninghub").strip().lower()
    return config.video_settings()["provider"]


def _comfy_endpoint_kwargs(endpoint_url: str | None, *, drain_only: bool = False) -> dict:
    """Pass base_url explicitly when routing across multiple nodes or to a non-default saved endpoint."""
    if not endpoint_url:
        return {}
    try:
        vcfg = config.video_settings()
    except ValueError:
        if _is_drain_only(drain_only):
            return {"base_url": endpoint_url}
        raise
    urls = vcfg["comfyui_urls"]
    if len(urls) > 1 or (urls and endpoint_url != urls[0]) or not urls:
        return {"base_url": endpoint_url}
    return {}


def _select_single_comfy_endpoint(log=None) -> str | None:
    vcfg = config.video_settings()
    urls = vcfg["comfyui_urls"]
    if not urls:
        return None
    if len(urls) == 1:
        return urls[0]
    pool = comfy.ComfyNodePool(urls, api_key=vcfg["comfyui_api_key"], log=log)
    pool.probe_all(fail_if_all_offline=True)
    return pool.healthy_urls()[0]


def _is_auth_rejection(exc: Exception) -> bool:
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, http.HTTPResponseError) and cause.status_code in (401, 403):
        return True
    text = str(exc)
    return any(
        tok in text
        for tok in ("HTTP 401", "HTTP 403", "Unauthorized", "Forbidden", '"_http_status": 401', '"_http_status": 403')
    )


def _terminal_failed_message(number: int, path: Path, error: object = None) -> str:
    reason = str(error or "").strip()
    if reason:
        return message("segment_terminal_failed_with_reason", number=number, reason=reason, path=path)
    return message("segment_terminal_failed", number=number, path=path)


def _segment_needs_tail(job_dir: Path, idx: int, rec: dict) -> bool:
    return _clip_needs_tail(job_dir, f"clips/seg{idx + 1}.mp4", rec)


def _clip_needs_tail(job_dir: Path, clip_path: str, rec: dict) -> bool:
    return (rec.get("phase") == "tail" and clip_path.endswith(".mp4")
            and not control.has_nonempty_regular_file(job_dir, f"{clip_path[:-4]}-last.jpg"))


def _segment_has_download(job_dir, idx, rec) -> bool:
    return bool(job_dir and isinstance(rec, dict) and not rec.get("terminal_failed")
                and video_download_recorded(rec)
                and control.require_nonempty_regular_file(job_dir, f"clips/seg{idx + 1}.mp4"))


def segment_download_complete(job_dir, idx, rec) -> bool:
    return _segment_has_download(job_dir, idx, rec) and not _segment_needs_tail(job_dir, idx, rec)


def segment_local_tail_pending(job_dir, idx, rec) -> bool:
    return _segment_has_download(job_dir, idx, rec) and _segment_needs_tail(job_dir, idx, rec)


def is_retryable_fs_write_error(exc: Exception) -> bool:
    if isinstance(exc, OSError):
        return exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1), errno.EROFS, errno.EACCES, errno.EPERM, errno.EIO)
    if isinstance(exc, (RuntimeError, subprocess.SubprocessError)):
        detail = getattr(exc, "stderr", None) or str(exc)
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        return any(reason in detail.lower() for reason in (
            "no space left on device", "disk quota exceeded", "read-only file system", "permission denied", "input/output error",
            "cannot allocate memory", "out of memory", "too many open files", "resource temporarily unavailable",
            "unrecognized option", "library not loaded", "cannot open shared object file", "symbol not found",
            "not enough space", "text file busy", "broken pipe",
        ))
    return False


def is_corrupt_media_tail_error(exc: Exception) -> bool:
    """Identify media errors that may warrant re-polling an accepted task."""
    if is_retryable_fs_write_error(exc):
        return False
    if isinstance(exc, RuntimeError):
        return str(exc).startswith("last_frame failed to extract a frame from ")
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    detail = exc.stderr or ""
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", errors="replace")
    return any(reason in detail.lower() for reason in (
        "moov atom not found", "invalid data found", "error while decoding",
        "invalid nal unit", "invalid packet size", "corrupt decoded frame", "partial file",
        "does not contain any stream", "matches no streams",
    ))


def _finish_segment_tail(job: Job, idx: int, clip: Path, tail: Path, *, duration: float | None = None) -> None:
    media.last_frame(clip, tail)
    with job.lock:
        rec = job.state["segs"][str(idx)]
        rec.pop("phase", None)
        rec.pop("media_task", None)
        rec.pop("error_code", None)
        rec["error"] = None
        job.save(durable=True)
    _retire_submit_backups(clip, key=str(idx), duration=duration)


def _generate_segment(
    job: Job,
    film: dict,
    seg: dict,
    pics: list[dict],
    *,
    reference_paths: list[Path] | None = None,
    node_pool: comfy.ComfyNodePool | None = None,
    abort: threading.Event | None = None,
    control_dir: Path | None = None,
    should_pause=None,
    retry_download: bool = False,
) -> dict:
    ctrl_dir = control_dir or job.dir
    pause_check = control.make_pause_checker(ctrl_dir, should_pause)
    i = seg["idx"]
    out = job.dir / "clips" / f"seg{i + 1}.mp4"
    tail = out.with_name(f"seg{i + 1}-last.jpg")
    _recover_segment_submit_backups(job.dir, str(i))
    rec = job.state["segs"].get(str(i)) or {}
    resumed_task = bool(rec.get("task"))
    prior_phase = rec.get("phase")
    local_tail_error = None
    if rec.get("terminal_failed"):
        raise RuntimeError(_terminal_failed_message(i + 1, job.file, rec.get("error")))
    if not retry_download:
        if segment_download_complete(job.dir, i, rec):
            _retire_submit_backups(out, key=str(i))
            return rec
        if segment_local_tail_pending(job.dir, i, rec):
            try:
                _finish_segment_tail(job, i, out, tail)
            except control.JobPaused:
                raise
            except (RuntimeError, subprocess.CalledProcessError) as exc:
                if not resumed_task or not is_corrupt_media_tail_error(exc):
                    raise
                local_tail_error = exc
            else:
                return rec
    if not resumed_task:
        if _is_drain_only():
            raise control.JobPaused(control_path=control.control_file(ctrl_dir))
        control.check_pause(ctrl_dir, should_pause=pause_check)
    provider_name = _video_provider_name(rec)
    backend = comfy if provider_name == "comfyui" else rh
    extra_provider = {"provider": provider_name}
    leased_endpoint: str | None = None
    reserved_inflight_endpoint: str | None = None
    endpoint_url: str | None = str(rec.get("comfyui_url") or "").strip() or None
    multi_node = bool(node_pool is not None and len(node_pool.urls) > 1)
    try:
        if not resumed_task:
            if rec.get("submission_unknown"):
                unknown_key = "comfy_submission_unknown" if provider_name == "comfyui" else "submission_unknown"
                raise RuntimeError(message(unknown_key, number=i + 1, path=str(job.file)))
            prior_rec = dict(rec)
            stashed = {"file": None, **_stash_billing(prior_rec, segment=True)}

            paths = _picture_paths(job, seg, pics) if reference_paths is None else reference_paths
            missing = [str(p) for p in paths if not p.exists()]
            if missing:
                raise SystemExit(f"第 {i + 1} 段缺参考图：{missing}")
            seed = int(rec["seed"] if rec.get("seed") is not None else random.randrange(10 ** 14, 10 ** 15))
            persisted_unknown = False

            def record_submission(unknown, endpoint_fields):
                nonlocal persisted_unknown
                with job.lock:
                    records = job.state["segs"]
                    key = str(i)
                    existed = key in records
                    previous = records.get(key)
                    current = dict(previous or {})
                    if unknown:
                        current.update(stashed)
                    else:
                        for field in stashed:
                            if field in prior_rec:
                                current[field] = prior_rec[field]
                            else:
                                current.pop(field, None)
                    current.update(submission_unknown=unknown, seed=seed, **endpoint_fields)
                    records[key] = current
                    try:
                        job.save(durable=True)
                    except BaseException:
                        if existed:
                            records[key] = previous
                        else:
                            del records[key]
                        raise
                    persisted_unknown = unknown

            def submit_segment(backend, graph, endpoint_fields, endpoint_kwargs):
                control.check_pause(ctrl_dir, should_pause=pause_check)
                key = str(i)
                with control.admission_scope(pause_check):
                    if (not prior_rec.get("file") and prior_rec.get("cny") is None
                            and control.require_nonempty_regular_file(job.dir, out.relative_to(job.dir))):
                        stashed.update(_stash_billing({**prior_rec, "file": str(out), "billing_complete": False}, segment=True))
                    leftovers = [path.name for path in (out, tail) if control.safe_child_exists(path.parent, path.name)]
                    with _protect_submit_media(out.parent, key, leftovers, submission_unknown=lambda: persisted_unknown) as backup:
                        task = backend.submit_with_retry(
                            graph, log=lambda detail: job.log(f"seg{i + 1}", detail),
                            record_submission=lambda unknown: record_submission(unknown, endpoint_fields),
                            **endpoint_kwargs,
                        )
                        if not task:
                            raise RuntimeError(f"Empty task ID for seg{i + 1}")
                    with job.lock:
                        records = job.state["segs"]
                        existed = key in records
                        previous = records.get(key, {})
                        records[key] = {**previous, **stashed, **endpoint_fields, "task": task, "media_task": task,
                                        "seed": seed, "submitted": time.time(), "phase": "poll", "submission_unknown": False}
                        records[key].pop("subtitles", None)
                        try:
                            job.save(durable=True)
                        except BaseException:
                            if not accepted_task_saved(job.file, task, kind="segs", key=key):
                                if existed:
                                    records[key] = previous
                                else:
                                    records.pop(key, None)
                            try:
                                print(f"Accepted task {task} for seg{i + 1}; state save failed", file=sys.stderr)
                            except OSError:
                                pass
                            raise
                    if backup is not None:
                        try:
                            _mark_submit_backup_committed(backup)
                        except OSError as exc:
                            print(message("film_assembly_cleanup_failed", path=backup, detail=exc), file=sys.stderr)

            if provider_name == "comfyui" and node_pool is not None:
                tried: set[str] = set()
                while True:
                    control.check_pause(ctrl_dir, should_pause=pause_check)
                    with control.admission_scope(pause_check):
                        cand = node_pool.acquire(exclude=tried, abort=abort)
                    tried.add(cand)
                    leased_endpoint = cand
                    endpoint_url = cand
                    ep_kw = _comfy_endpoint_kwargs(endpoint_url)
                    control.check_pause(ctrl_dir, should_pause=pause_check)
                    job.put("segs", str(i), phase="upload", h3_reference_version=reference_version(paths))
                    try:
                        with control.admission_scope(pause_check):
                            names = comfy.upload_many(paths, **ep_kw)
                    except control.JobPaused:
                        raise
                    except Exception as exc:
                        node_pool.mark_unhealthy(cand, f"{type(exc).__name__}: {str(exc)[:120]}")
                        leased_endpoint = None
                        if node_pool.healthy_count() > 0 and any(u not in tried for u in node_pool.healthy_urls()):
                            job.log("pool", message("comfy_node_failover", number=i + 1, node=comfy.endpoint_label(cand)))
                            continue
                        raise
                    g = comfy.graph(rec["h3"], names, seg["seconds"], film["aspect"], seed)
                    control.check_pause(ctrl_dir, should_pause=pause_check)
                    job.put("segs", str(i), phase="submit")
                    key_fp = comfy.key_fingerprint(comfy.key_for_endpoint(endpoint_url, config.comfy_key()))
                    extra_with_ep = {
                        **extra_provider,
                        "comfyui_url": endpoint_url,
                        **({"comfyui_key_fp": key_fp} if key_fp else {}),
                    }
                    try:
                        submit_segment(comfy, g, extra_with_ep, ep_kw)
                    except control.JobPaused:
                        raise
                    except Exception as exc:
                        if persisted_unknown:
                            raise
                        can_failover = (
                            (isinstance(exc, comfy.SubmissionRejected) and _is_auth_rejection(exc))
                            or comfy._is_tunnel_offline_error(exc)
                        )
                        if can_failover or not isinstance(exc, comfy.SubmissionRejected):
                            node_pool.mark_unhealthy(cand, f"{type(exc).__name__}: {str(exc)[:120]}")
                            leased_endpoint = None
                        if can_failover and node_pool.healthy_count() > 0 and any(u not in tried for u in node_pool.healthy_urls()):
                            job.log("pool", message("comfy_node_failover", number=i + 1, node=comfy.endpoint_label(cand)))
                            continue
                        raise
                    job.log(
                        "submitted", f"seg{i + 1}", f"node {comfy.endpoint_label(endpoint_url)}",
                        f"seed {seed}", f"≈¥{backend.estimate_cny(seg['seconds'])}",
                    )
                    rec = job.state["segs"][str(i)]
                    break
            else:
                control.check_pause(ctrl_dir, should_pause=pause_check)
                if provider_name == "comfyui":
                    endpoint_url = _select_single_comfy_endpoint(log=lambda detail: job.log("pool", detail))
                ep_kw = _comfy_endpoint_kwargs(endpoint_url) if provider_name == "comfyui" else {}
                key_fp = (
                    comfy.key_fingerprint(comfy.key_for_endpoint(endpoint_url, config.comfy_key()))
                    if provider_name == "comfyui" and endpoint_url
                    else ""
                )
                extra_with_ep = {
                    **extra_provider,
                    **({"comfyui_url": endpoint_url} if provider_name == "comfyui" and endpoint_url else {}),
                    **({"comfyui_key_fp": key_fp} if key_fp else {}),
                }
                control.check_pause(ctrl_dir, should_pause=pause_check)
                job.put("segs", str(i), phase="upload", h3_reference_version=reference_version(paths))
                with control.admission_scope(pause_check):
                    if provider_name == "comfyui":
                        names = comfy.upload_many(paths, **ep_kw)
                    else:
                        names = backend.upload_many(paths) if hasattr(backend, "upload_many") else [backend.upload(p) for p in paths]
                g = backend.graph(rec["h3"], names, seg["seconds"], film["aspect"], seed)
                control.check_pause(ctrl_dir, should_pause=pause_check)
                job.put("segs", str(i), phase="submit")
                submit_segment(backend, g, extra_with_ep, ep_kw)
                job.log("submitted", f"seg{i + 1}", f"seed {seed}", f"≈¥{backend.estimate_cny(seg['seconds'])}")
                rec = job.state["segs"][str(i)]
        elif provider_name == "comfyui":
            drain_mode = _is_drain_only()
            endpoint_url = str(rec.get("comfyui_url") or "").strip() or (_safe_video_settings(drain_mode)["comfyui_url"] or None)
            endpoint_url = _relocate_trycloudflare_endpoint(job, i, rec, endpoint_url)
            comfy.assert_resume_endpoint_key_allowed(
                endpoint_url, expected_key_fp=rec.get("comfyui_key_fp"), allow_invalid_config=drain_mode
            )
            if node_pool is not None and endpoint_url:
                node_pool.reserve_inflight(endpoint_url)
                reserved_inflight_endpoint = endpoint_url

        provider_name = _video_provider_name(rec)
        backend = comfy if provider_name == "comfyui" else rh
        if provider_name == "comfyui" and not endpoint_url:
            endpoint_url = str(rec.get("comfyui_url") or "").strip() or (_safe_video_settings()["comfyui_url"] or None)
        if provider_name == "comfyui" and _is_drain_only():
            if not endpoint_url:
                raise config.MissingConfiguration("ComfyUI: missing COMFYUI_URL")
            if config.comfy_requires_api_key(endpoint_url) and not config.comfy_key():
                raise config.MissingConfiguration("ComfyUI: missing COMFYUI_API_KEY")
        ep_kw = _comfy_endpoint_kwargs(endpoint_url) if provider_name == "comfyui" else {}
        extra_provider = {"provider": provider_name, **({"comfyui_url": endpoint_url} if provider_name == "comfyui" and endpoint_url else {})}
        defer_poll_phase = (resumed_task and prior_phase is None and rec.get("media_task") == rec["task"]
                            and control.require_nonempty_regular_file(job.dir, out.relative_to(job.dir)))
        if resumed_task and prior_phase not in ("download", "tail") and not defer_poll_phase:
            job.put("segs", str(i), phase="poll")
        poll_interval = 5 if provider_name == "comfyui" else 20
        poll_limit = 1440 if provider_name == "comfyui" else 360
        started_at = float(rec.get("submitted") or time.time())
        last_progress_sig = None
        last_progress_log = 0.0
        last_progress_save = 0.0
        saw_running = False
        for _ in range(poll_limit):
            try:
                st = backend.poll(rec["task"], **ep_kw) if provider_name == "comfyui" else backend.poll(rec["task"])
            except Exception as exc:
                if provider_name == "comfyui" and node_pool is not None and endpoint_url:
                    node_pool.mark_unhealthy(endpoint_url, f"{type(exc).__name__}: {str(exc)[:120]}")
                    if leased_endpoint == endpoint_url:
                        leased_endpoint = None
                raise
            if st["state"] != "running":
                break
            if not st.get("unconfirmed"):
                saw_running = True
                if defer_poll_phase:
                    job.put("segs", str(i), phase="poll")
                    defer_poll_phase = False
            if provider_name == "comfyui":
                now = time.time()
                elapsed = max(0.0, now - started_at)
                live_info = st if "stage" in st else comfy.live_progress(rec["task"], queued=bool(st.get("queued")), **ep_kw)
                prog = comfy.progress_payload(live_info, elapsed_s=elapsed, endpoint=endpoint_url if multi_node else None)
                sig = (prog["stage"], prog["step"], prog["max_steps"], prog["queue_position"])
                if sig != last_progress_sig or (now - last_progress_save) >= 15.0:
                    job.put("segs", str(i), live_progress=prog)
                    last_progress_save = now
                if sig != last_progress_sig or (now - last_progress_log) >= 20.0:
                    job.log(
                        "progress", f"seg{i + 1}",
                        comfy.format_progress(live_info, elapsed_s=elapsed, include_node=multi_node),
                    )
                    last_progress_sig = sig
                    last_progress_log = now
            time.sleep(poll_interval)
        else:
            label = "ComfyUI" if provider_name == "comfyui" else "RunningHub"
            raise RuntimeError(f"{label} poll timed out for seg{i + 1} task {rec['task']}")
        with job.lock:
            cur_seg = job.state["segs"].setdefault(str(i), {})
            if "live_progress" in cur_seg:
                cur_seg.pop("live_progress", None)
                job.save()
        bound_clip = resumed_task and not saw_running and (
            prior_phase == "tail" or (prior_phase in (None, "download") and rec.get("media_task") == rec["task"])
        )
        if st["state"] == "failed":
            err = st.get("error")
            moderated = st.get("moderation_failed") or frames.is_moderation_error(err)
            try:
                has_live_clip = control.require_nonempty_regular_file(job.dir, out.relative_to(job.dir))
                readable_clip = has_live_clip
            except OSError:
                has_live_clip, readable_clip = True, False
            corrupt_clip = False
            if bound_clip and readable_clip and not moderated:
                # A failed tail extraction can leave a valid, paid video on disk.
                try:
                    duration = media.duration(out, require_video=True)
                except subprocess.CalledProcessError as exc:
                    if not is_corrupt_media_tail_error(exc):
                        raise
                    corrupt_clip = True
                else:
                    corrupt_clip = duration <= 0
                    if duration > 0:
                        with job.lock:
                            cur = job.state["segs"][str(i)]
                            billing = _settled_billing(
                                cur, {"cny": st.get("cny"), "coins": st.get("coins"),
                                      "run_s": st.get("run_seconds"), "billing_complete": False},
                                rec["task"], resumed=True, segment=True,
                            )
                            clear_prior_billing(cur)
                            for field in ("clip_prompts", "manual_rewrite"):
                                cur.pop(field, None)
                            cur.update(file=str(out), phase="tail", media_task=rec["task"],
                                       error=None, submission_unknown=False, **billing, **extra_provider)
                            job.save(durable=True)
                        if local_tail_error is not None:
                            raise local_tail_error
                        _finish_segment_tail(job, i, out, tail, duration=duration)
                        return cur
            if provider_name == "comfyui" and st.get("prompt_lost") and node_pool is not None and endpoint_url:
                node_pool.mark_unhealthy(endpoint_url, str(err or "prompt lost")[:120])
                if leased_endpoint == endpoint_url:
                    leased_endpoint = None
            if bound_clip and readable_clip and (moderated or corrupt_clip):
                control.safe_unlink_child(out.parent, out.name)
                control.safe_unlink_child(tail.parent, tail.name)
                control.fsync_directory(out.parent)
            with job.lock:
                cur = job.state["segs"][str(i)]
                incoming = {field: st.get(source) for field, source in
                            (("cny", "cny"), ("coins", "coins"), ("run_s", "run_seconds"))
                            if st.get(source) is not None}
                incoming["billing_complete"] = (st.get("billing_complete", True) is True
                                                and not (has_live_clip and cur.get("cny") is None))
                billing = _settled_billing(cur, incoming, rec["task"], resumed=resumed_task,
                                           segment=True, has_output=has_live_clip and not bound_clip)
                clear_prior_billing(cur)
                cur.pop("media_task", None)
                cur.update(file=None, phase=None, terminal_failed=True, submission_unknown=False,
                           error=err, **billing, **extra_provider)
                job.save(durable=True)
            if err:
                job.log("failed", f"seg{i + 1}", str(err))
            raise RuntimeError(_terminal_failed_message(i + 1, job.file, err))
        preserve_tail = bound_clip and (prior_phase == "tail" or (video_download_recorded(rec)
            and (rec.get("file") or control.has_nonempty_regular_file(job.dir, out.relative_to(job.dir)))
            and not control.has_nonempty_regular_file(job.dir, tail.relative_to(job.dir))))
        needs_binding = resumed_task and not bound_clip
        incoming = {"cny": st.get("cny"), "coins": st.get("coins"), "run_s": st.get("run_seconds"),
                    "billing_complete": st.get("billing_complete", True) is True
                    and frames.finite_nonnegative_number(st.get("cny")) is not None}
        with job.lock:
            cur = job.state["segs"][str(i)]
            billing = _settled_billing(cur, incoming, rec["task"], resumed=resumed_task, segment=True)
            clear_prior_billing(cur)
            if not preserve_tail and (not bound_clip or not video_download_recorded(cur)
                                       or not control.has_nonempty_regular_file(job.dir, out.relative_to(job.dir))):
                cur["file"] = None
            if needs_binding:
                cur.pop("media_task", None)
            cur.update(phase="tail" if preserve_tail else "download", **billing)
            job.save(durable=True)

        def bind_download():
            job.put("segs", str(i), media_task=rec["task"], durable=True)

        _publish_video_download(st["url"], out, key=str(i), provider=provider_name, tail=tail,
                                bind=bind_download if needs_binding else None)
        with job.lock:
            cur = job.state["segs"].setdefault(str(i), {})
            cur.pop("clip_prompts", None)
            cur.pop("manual_rewrite", None)
            billing = _settled_billing(cur, incoming, rec["task"], resumed=resumed_task, segment=True)
            clear_prior_billing(cur)
            cur.update(file=str(out), phase="tail", media_task=rec["task"], submission_unknown=False,
                       wall_s=round(time.time() - float(rec.get("submitted") or time.time())), error=None,
                       **billing, **extra_provider)
            job.save(durable=True)
        _finish_segment_tail(job, i, out, tail)
        cost_label = f"¥{billing['cny']:.3f}" if billing["billing_complete"] and billing["cny"] is not None else "—"
        job.log("done", f"seg{i + 1}", cost_label, f"{billing['run_s']} s on the GPU")
        return job.state["segs"][str(i)]
    finally:
        if node_pool is not None:
            if leased_endpoint is not None:
                node_pool.release(leased_endpoint)
            if reserved_inflight_endpoint is not None:
                node_pool.release_inflight(reserved_inflight_endpoint)


def _has_inflight_task(job: Job, seg: dict) -> bool:
    idx = seg["idx"]
    rec = job.state["segs"].get(str(idx)) or {}
    if rec.get("task"):
        return not rec.get("terminal_failed") and not segment_download_complete(job.dir, idx, rec)
    return segment_local_tail_pending(job.dir, idx, rec)


def preexisting_segment_blocker(job: Job, segs: list[dict]) -> dict | None:
    for seg in segs:
        rec = job.state["segs"].get(str(seg["idx"])) or {}
        if segment_download_complete(job.dir, seg["idx"], rec):
            continue
        if rec.get("terminal_failed") or (rec.get("submission_unknown") and not rec.get("task")) or rec.get("attempt_blocked"):
            return seg
    return None


def _all_segments_complete(job: Job, segs: list[dict]) -> bool:
    for seg in segs:
        rec = job.state["segs"].get(str(seg["idx"])) or {}
        if not segment_download_complete(job.dir, seg["idx"], rec):
            return False
    return True


def stage_generate(job: Job, film: dict, segs: list[dict], pics: dict, mode: str, *, should_pause=None, drain_only: bool = False):
    drain_only = _is_drain_only(drain_only)
    token = _DRAIN_ONLY.set(True) if drain_only else None
    try:
        return _stage_generate_impl(job, film, segs, pics, mode, should_pause=should_pause, drain_only=drain_only)
    finally:
        if token is not None:
            _DRAIN_ONLY.reset(token)


def _stage_generate_impl(job: Job, film: dict, segs: list[dict], pics: dict, mode: str, *, should_pause=None, drain_only: bool = False):
    drain_only = _is_drain_only(drain_only)
    (job.dir / "clips").mkdir(exist_ok=True)
    pause_check = control.make_pause_checker(job.dir, should_pause)
    chained = any(p["kind"] == "prev" for ps in pics.values() for p in ps)
    blocker = preexisting_segment_blocker(job, segs)
    if blocker is not None:
        inflight_segs = [s for s in segs if _has_inflight_task(job, s)]
        first_error = None
        if chained:
            for s in inflight_segs:
                try:
                    gen_segment(job, film, s, pics[s["idx"]], should_pause=pause_check)
                except BaseException as exc:
                    first_error = _prefer_error(first_error, exc)
        elif inflight_segs:
            try:
                max_workers = max(1, config.video_settings()["concurrency"])
            except ValueError:
                if not drain_only:
                    raise
                max_workers = 2
            pool = ThreadPoolExecutor(max_workers)
            try:
                pause_kw = {"should_pause": pause_check} if pause_check is not None else {}
                futures = [pool.submit(contextvars.copy_context().run, gen_segment, job, film, s, pics[s["idx"]], **pause_kw) for s in inflight_segs]
                for future in futures:
                    try:
                        future.result()
                    except BaseException as exc:
                        first_error = _prefer_error(first_error, exc)
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
        if first_error is not None:
            raise first_error
        if drain_only or (pause_check is not None and pause_check()):
            raise control.JobPaused(control_path=control.control_file(job.dir))
        blocker_rec = job.state["segs"].get(str(blocker["idx"])) or {}
        if blocker_rec.get("attempt_blocked") and not blocker_rec.get("terminal_failed"):
            raise RuntimeError(blocker_rec.get("error") or message(
                "segment_generation_failed", number=blocker["idx"] + 1, phase="prepare", error_type="RuntimeError"))
        if pause_check is not None:
            gen_segment(job, film, blocker, pics[blocker["idx"]], should_pause=pause_check)
        else:
            gen_segment(job, film, blocker, pics[blocker["idx"]])
        return
    if chained:                                         # each segment starts from the one before
        first_error = None
        paused = False
        for seg in segs:
            is_inflight = _has_inflight_task(job, seg)
            if not is_inflight:
                if drain_only:
                    continue
                if first_error is not None:
                    continue
                if paused or (pause_check is not None and pause_check()):
                    paused = True
                    continue
            try:
                if pause_check is not None:
                    gen_segment(job, film, seg, pics[seg["idx"]], should_pause=pause_check)
                else:
                    gen_segment(job, film, seg, pics[seg["idx"]])
            except BaseException as exc:
                if isinstance(exc, control.JobPaused):
                    paused = True
                first_error = _prefer_error(first_error, exc)
        if first_error is not None:
            raise first_error
        if paused or (pause_check is not None and pause_check()):
            raise control.JobPaused(control_path=control.control_file(job.dir))
        if drain_only and not _all_segments_complete(job, segs):
            raise control.JobPaused(control_path=control.control_file(job.dir))
    else:
        inflight_segs = [s for s in segs if _has_inflight_task(job, s)]
        other_segs = [] if drain_only else [s for s in segs if not _has_inflight_task(job, s)]
        try:
            vcfg = config.video_settings()
        except ValueError:
            if not drain_only:
                raise
            vcfg = {"provider": "runninghub", "comfyui_urls": [], "comfyui_api_key": "", "concurrency": 2}
        node_pool: comfy.ComfyNodePool | None = None
        if vcfg["provider"] == "comfyui" and len(vcfg["comfyui_urls"]) > 1:
            pending_new = [
                s for s in other_segs
                if not segment_download_complete(job.dir, s["idx"], job.state["segs"].get(str(s["idx"])))
            ]
            if pending_new or inflight_segs:
                node_pool = comfy.ComfyNodePool(
                    vcfg["comfyui_urls"],
                    api_key=vcfg["comfyui_api_key"],
                    log=lambda detail: job.log("pool", detail),
                )
                if pending_new:
                    node_pool.probe_all(fail_if_all_offline=not inflight_segs)
        abort = threading.Event()
        configured_concurrency = max(1, vcfg["concurrency"])
        new_seg_sem = threading.Semaphore(configured_concurrency)

        pause_kw = {"should_pause": pause_check} if pause_check is not None else {}

        def run_inflight(seg):
            drain_tok = _DRAIN_ONLY.set(True) if drain_only else None
            try:
                if node_pool is not None:
                    return gen_segment(job, film, seg, pics[seg["idx"]], node_pool=node_pool, **pause_kw)
                return gen_segment(job, film, seg, pics[seg["idx"]], **pause_kw)
            except BaseException:
                abort.set()
                if node_pool is not None:
                    node_pool.notify_all()
                raise
            finally:
                if drain_tok is not None:
                    _DRAIN_ONLY.reset(drain_tok)

        def run_other(seg):
            if abort.is_set():
                return
            if pause_check is not None and pause_check():
                abort.set()
                if node_pool is not None:
                    node_pool.notify_all()
                raise control.JobPaused(control_path=control.control_file(job.dir))
            with new_seg_sem:
                if abort.is_set():
                    return
                if pause_check is not None and pause_check():
                    abort.set()
                    if node_pool is not None:
                        node_pool.notify_all()
                    raise control.JobPaused(control_path=control.control_file(job.dir))
                try:
                    if node_pool is not None:
                        gen_segment(job, film, seg, pics[seg["idx"]], node_pool=node_pool, abort=abort, **pause_kw)
                    else:
                        gen_segment(job, film, seg, pics[seg["idx"]], **pause_kw)
                except comfy.DispatchAbortedError:
                    return
                except BaseException:
                    abort.set()
                    if node_pool is not None:
                        node_pool.notify_all()
                    raise

        effective_workers = configured_concurrency
        if node_pool is not None:
            effective_workers = max(
                len(inflight_segs),
                min(effective_workers, max(1, node_pool.healthy_count() or len(node_pool.urls))),
            )
        pool = ThreadPoolExecutor(effective_workers)
        first_error = None
        try:
            # Pre-reserve ComfyUI inflight endpoints before dispatching new work so new segments never crowd inflight nodes.
            inflight_pairs: list[tuple[dict, str | None]] = []
            unsubmitted_reserved: list[str] = []
            for s in inflight_segs:
                res_ep: str | None = None
                if node_pool is not None:
                    rec_s = job.state["segs"].get(str(s["idx"])) or {}
                    local_tail = segment_local_tail_pending(job.dir, s["idx"], rec_s)
                    if not local_tail and _video_provider_name(rec_s) == "comfyui":
                        ep_s = str(rec_s.get("comfyui_url") or "").strip() or (vcfg["comfyui_url"] or "")
                        ep_s = _relocate_trycloudflare_endpoint(job, s["idx"], rec_s, ep_s) or ""
                        if ep_s:
                            node_pool.reserve_inflight(ep_s)
                            res_ep = ep_s
                            unsubmitted_reserved.append(ep_s)
                inflight_pairs.append((s, res_ep))
            try:
                def run_inflight_releasing(seg, reserved_ep: str | None):
                    try:
                        return run_inflight(seg)
                    finally:
                        if node_pool is not None and reserved_ep:
                            node_pool.release_inflight(reserved_ep)

                inflight_futures = []
                for s, res_ep in inflight_pairs:
                    fut = pool.submit(run_inflight_releasing, s, res_ep)
                    if res_ep and res_ep in unsubmitted_reserved:
                        unsubmitted_reserved.remove(res_ep)
                    inflight_futures.append(fut)
                other_futures = [pool.submit(run_other, s) for s in other_segs]
            finally:
                if node_pool is not None:
                    for leftover_ep in unsubmitted_reserved:
                        node_pool.release_inflight(leftover_ep)
            for future in inflight_futures:
                try:
                    future.result()
                except BaseException as exc:
                    first_error = _prefer_error(first_error, exc)
                    abort.set()
                    if node_pool is not None:
                        node_pool.notify_all()
                    for pending_future in other_futures:
                        pending_future.cancel()
            for future in other_futures:
                try:
                    future.result()
                except BaseException as exc:
                    first_error = _prefer_error(first_error, exc)
                    abort.set()
                    if node_pool is not None:
                        node_pool.notify_all()
                    for pending_future in other_futures:
                        pending_future.cancel()
            if first_error is not None:
                raise first_error
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        if pause_check is not None and pause_check():
            raise control.JobPaused(control_path=control.control_file(job.dir))
        if drain_only and not _all_segments_complete(job, segs):
            raise control.JobPaused(control_path=control.control_file(job.dir))


def stage_check(job: Job, film: dict, segs: list[dict], *, should_pause=None):
    """Burned-subtitle check on every segment with lines (and every segment when the film has any lines)."""
    if not config.SUBTITLE_CHECKS_ENABLED:
        return
    if not normalize_speech(film.get("speech")) or not any(
        isinstance(s.get("line"), str) and s["line"].strip() for s in film["shots"]
    ):
        return
    total_segments = len(plan(film["shots"], enforce_limit=False))
    pause_kw = {"should_pause": should_pause} if should_pause is not None else {}
    for seg in segs:
        rec = job.state["segs"].get(str(seg["idx"])) or {}
        if "subtitles" in rec or not rec.get("file"):
            continue
        job.log("check", message("subtitle_check_start", number=seg["idx"] + 1, total=total_segments))
        try:
            clip = Path("clips") / f"seg{seg['idx'] + 1}.mp4"
            if not control.has_nonempty_regular_file(job.dir, clip):
                raise FileNotFoundError(job.dir / clip)
            res = check.subtitles(job.dir / clip, **pause_kw)
        except control.JobPaused:
            raise
        except Exception as exc:                        # a check that can't run is reported, not fatal
            res = {"checked": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        job.put("segs", str(seg["idx"]), subtitles=res)
        job.log("check", message("subtitle_check_failed", number=seg["idx"] + 1, error=res["error"]) if res.get("error")
                else message("subtitle_check_done", number=seg["idx"] + 1))
        if res.get("burned_text"):
            job.log("SUBTITLES", f"seg{seg['idx'] + 1}", res.get("text"))


def _read_preflight_snapshot(path):
    try:
        result = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    if (not isinstance(result, dict) or not isinstance(result.get("meta"), dict)
            or not isinstance(result.get("warnings"), list)
            or not all(isinstance(warning, dict) for warning in result["warnings"])
            or result.get("status") not in ("complete", "partial", "unsupported", "invalid")):
        raise ValueError("invalid preflight snapshot")
    return result


def _save_preflight_snapshot(path, result):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(result, stream, ensure_ascii=True, indent=2)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _read_preflight_snapshot(path)
        return result
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _log_preflight(job, result):
    meta = result["meta"]
    if meta.get("rate_config_fallback"):
        job.log("preflight", "[WARN]", message("dialogue_rate_config_fallback"))
    if result["status"] != "complete":
        job.log("preflight", "[WARN]", preflight.summary_message(result, message))
    for warning in result["warnings"]:
        parts = ["preflight", "[WARN]"]
        if warning["shot"] is not None:
            parts.append(f"shot#{warning['shot']}")
        parts.append(preflight.warning_message(warning, message))
        preview = sanitize_line_preview(warning.get("line_preview", ""))
        if preview:
            parts.append(preview)
        job.log(*parts)


def _preflight_source_hash(script):
    canonical = json.dumps(script, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _preflight_candidate(job, source, *, script=None, normalized_times=False):
    if config.env("H3_SKIP_PREFLIGHT") == "1":
        return None, False
    try:
        cached = _read_preflight_snapshot(job.dir / "inputs" / "preflight.json")
        if cached is not None:
            before = cached["meta"].get("source_sha256")
            if normalized_times or script is None or not before or before == _preflight_source_hash(script):
                return cached, False
        if script is None:
            script = preflight.read_script(source)
        result = preflight.inspect_automatic(script, os.environ, normalized_times=normalized_times)
        if not normalized_times:
            result["meta"]["source_sha256"] = _preflight_source_hash(script)
        if cached is not None:
            result["meta"]["source_changed"] = True
        return result, cached is None
    except (OSError, ValueError, RecursionError) as exc:
        job.log("preflight", "[WARN]", message("dialogue_pipeline_unavailable", detail=type(exc).__name__))
        return None, False


def _publish_preflight(job, result, fresh, *, normalized_times):
    if result is None:
        return
    try:
        if fresh and not normalized_times:
            path = job.dir / "inputs" / "preflight.json"
            stored = _save_preflight_snapshot(path, result)
            if stored["meta"].get("source_sha256") != result["meta"]["source_sha256"]:
                result["meta"]["source_changed"] = True
            else:
                result = stored
        elif fresh and (result["warnings"] or result["status"] != "complete"):
            job.log("preflight", "[WARN]", message("dialogue_provenance_unknown",
                    fingerprint=result["meta"]["effective_config_sha256"]))
        if result["meta"].get("source_changed"):
            job.preflight_override = result
            job.log("preflight", "[WARN]", message("dialogue_source_changed"))
        _log_preflight(job, result)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        job.log("preflight", "[WARN]", message("dialogue_pipeline_unavailable", detail=type(exc).__name__))


def log_created_preflight(job, source):
    normalized_times = source == job.dir / "inputs" / "film.json" and source.with_name("request.json").is_file()
    candidate = _preflight_candidate(job, source, normalized_times=normalized_times)
    _publish_preflight(job, *candidate, normalized_times=normalized_times)


def preflight_report_lines(job, script):
    try:
        result = getattr(job, "preflight_override", None) or _read_preflight_snapshot(job.dir / "inputs" / "preflight.json")
        unknown = result is None
        if unknown:
            if config.env("H3_SKIP_PREFLIGHT") == "1":
                return []
            result = preflight.inspect_automatic(script, os.environ, normalized_times=True)
        return _render_report_preflight(result, script, unknown)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        return [f"## {message('dialogue_title')}", "",
                message("dialogue_pipeline_unavailable", detail=type(exc).__name__), ""]


def _render_report_preflight(result, script, unknown):
    meta = result["meta"]
    if not (result["warnings"] or result["status"] != "complete" or meta.get("rate_config_fallback") or meta.get("source_changed")):
        return []
    lines = [f"## {message('dialogue_title')}", ""]
    if unknown:
        lines.extend([message("dialogue_provenance_unknown", fingerprint=result["meta"]["effective_config_sha256"]), ""])
    if meta.get("source_changed"):
        lines.extend([message("dialogue_source_changed"), ""])
    if meta.get("rate_config_fallback"):
        lines.extend([message("dialogue_rate_config_fallback"), ""])
    if meta["calibration_status"] == "provisional":
        lines.extend([message("dialogue_provisional"), ""])
    speech = normalize_speech(script.get("speech"))
    if speech and speech != "zh":
        lines.extend([message("dialogue_non_zh"), ""])
    if result["status"] != "complete":
        lines.extend([preflight.summary_message(result, message), ""])
    if result["warnings"]:
        headers = [message(f"dialogue_warn_{column}") for column in ("shot", "message", "preview")]
        lines += ["| " + " | ".join(headers) + " |", "|---|---|---|"]
        for warning in result["warnings"]:
            shot = str(warning["shot"]) if warning["shot"] is not None else "—"
            raw_shot = warning.get("raw_shot")
            if raw_shot is not None and raw_shot != warning["shot"]:
                shot = message("dialogue_raw_shot", shot=shot, raw_shot=raw_shot)
            cells = [shot, preflight.warning_message(warning, message), sanitize_line_preview(warning.get("line_preview", ""))]
            lines.append("| " + " | ".join(escape_markdown_cell(cell) for cell in cells) + " |")
        lines.append("")
    return lines


def _report_metric(records, field, *, segment=False):
    if not isinstance(records, dict):
        return None
    total = 0.0
    for record in records.values():
        if not isinstance(record, dict):
            return None
        record = dict(record)
        collapse_prior_billing(record, segment=segment)
        if field == "cny" and record.get("billing_complete", True) is not True:
            return None
        value = record.get(field)
        if value is None and not record.get("file"):
            continue
        parsed = frames.finite_nonnegative_number(value)
        if parsed is None:
            return None
        total += parsed
    return frames.finite_nonnegative_number(total)


def report(job: Job, film: dict, segs: list[dict], mode: str, final: Path) -> Path:
    frame_records = job.state.get("frames")
    segment_records = job.state.get("segs")
    fr = _report_metric(frame_records, "cny")
    gen = _report_metric(segment_records, "cny", segment=True)
    total = frames.finite_nonnegative_number(fr + gen) if fr is not None and gen is not None else None
    frame_cost = f"¥{fr:.2f}" if fr is not None else "—"
    video_cost = f"¥{gen:.2f}" if gen is not None else "—"
    total_cost = f"¥{total:.2f}" if total is not None else "—"
    gpu = _report_metric(segment_records, "run_s", segment=True)
    gpu_time = f"{gpu / 60:.1f}" if gpu is not None else "—"
    now = time.time()
    started = frames.finite_nonnegative_number(job.state.get("t_start"))
    wall = now - started if started is not None else 0.0
    frame_count = len(frame_records) if isinstance(frame_records, dict) else 0
    lines = [f"# {film.get('title') or job.dir.name}", "",
             f"成片 `{final.name}`，{media.duration(final):.1f} 秒，{len(segs)} 段，分镜图模式 {mode}。", "",
             f"花费：分镜图 {frame_count} 张 {frame_cost}，H3 生成 {video_cost}，合计 {total_cost}；"
             f"GPU {gpu_time} 分钟，这次运行墙钟 {wall / 60:.0f} 分钟（续跑只算这一次）。", ""]
    lines += preflight_report_lines(job, film)
    rows = []
    burned_segments = []
    for s in segs:
        r = segment_records.get(str(s["idx"])) if isinstance(segment_records, dict) else None
        r = dict(r) if isinstance(r, dict) else {}
        collapse_prior_billing(r, segment=True)
        sub = r.get("subtitles")
        sub = sub if isinstance(sub, dict) else {}
        burned = sub.get("burned_text")
        if burned:
            burned_segments.append(s["idx"] + 1)
        cny = frames.finite_nonnegative_number(r.get("cny"))
        gpu_s = frames.finite_nonnegative_number(r.get("run_s"))
        cost = f"¥{cny:.3f}" if cny is not None and r.get("billing_complete", True) is True else "—"
        runtime = f"{gpu_s:g}" if gpu_s is not None else "—"
        pictures = r.get("pics")
        text = f"烧字幕：{sub.get('text', '')}" if burned else ("干净" if sub.get("checked") else "—")
        rows.append(f"| {s['idx'] + 1} | {_num(s['start'])}–{_num(s['end'])} | {len(pictures) if isinstance(pictures, list) else 0} | "
                    f"{cost} | {runtime} | {text} |")
    if burned_segments:
        lines += ["**烧字幕了**：" + "、".join(f"第 {number} 段" for number in burned_segments)
                  + "。用 `--redo N` 换种子重跑这一段，或者删掉那句台词。", ""]
    lines += ["| 段 | 秒 | 参考图 | 费用 | GPU 秒 | 字幕检查 |", "|---|---|---|---|---|---|", *rows]
    p = job.dir / "report.md"
    control.atomic_write_text_safe(p, "\n".join(lines) + "\n")
    return p


def video_download_recorded(record: dict) -> bool:
    # New clipless records can carry charges from earlier tasks.
    # Older records that omit the file field are still checked against the actual media.
    return ("file" not in record or bool(record["file"])) and (
        record.get("cny") is not None or record.get("billing_complete") is False
    )


def _segment_task_unresolved(rec: dict, *, job_dir: Path | None = None, clip_path: str | None = None) -> bool:
    if not isinstance(rec, dict):
        return False
    if rec.get("submission_unknown") and not rec.get("task"):
        return True
    if not rec.get("task") or rec.get("terminal_failed"):
        return False
    if job_dir is None or clip_path is None:
        return not (rec.get("file") and video_download_recorded(rec))
    return (not video_download_recorded(rec) or not control.has_nonempty_regular_file(job_dir, clip_path)
            or _clip_needs_tail(job_dir, clip_path, rec))


def invalidated_segment_records(records: dict, mode: str, redo: list[int] | None, *, job_dir: Path | None = None) -> dict:
    invalidated = {}
    for key, rec in records.items():
        if not isinstance(rec, dict) or not isinstance(key, str) or not key.isascii() or not key.isdecimal():
            continue
        number = int(key) + 1
        if not any(number == n or (mode != "shot" and number > n) for n in redo or []):
            continue
        if _segment_task_unresolved(rec, job_dir=job_dir, clip_path=f"clips/seg{number}.mp4"):
            invalidated[key] = dict(rec)
            continue
        replacement = {field: rec[field] for field in
                       ("zh", "h3", "h3_source", "h3_reference_version", "prompt_override", "manual_rewrite", "billed_edit_revision")
                       if field in rec}
        clip_path = f"clips/seg{number}.mp4"
        has_clip = job_dir is not None and control.require_nonempty_regular_file(job_dir, clip_path)
        if (has_clip or rec.get("file") or rec.get("billing_complete", True) is not True or has_prior_billing(rec)
                or any(rec.get(field) is not None for field in ("cny", "coins", "run_s"))):
            previous = {**rec, "file": clip_path} if has_clip and not rec.get("file") else rec
            billing = _settled_billing(previous, {}, None, resumed=False, segment=True)
            billing.pop("billed_task")
            replacement.update(file=None, **billing)
        invalidated[key] = replacement
    return invalidated


def unaffected_segment_blocker(job: Job, mode: str, redo: list[int] | None, *, planned_count: int | None = None) -> dict | None:
    raw_inv = invalidated_segment_records(job.state["segs"], mode, redo, job_dir=job.dir)
    actually_invalidated = {
        k for k in raw_inv
        if not _segment_task_unresolved(job.state["segs"][k], job_dir=job.dir, clip_path=f"clips/seg{int(k) + 1}.mp4")
    }
    indices = (
        range(planned_count)
        if planned_count is not None
        else [int(k) for k in sorted(job.state["segs"], key=int)]
    )
    unaffected = [{"idx": idx} for idx in indices if str(idx) not in actually_invalidated]
    return preexisting_segment_blocker(job, unaffected)


def _mark_submit_backup_committed(backup: Path) -> None:
    control.atomic_write_text_safe(backup / ".committed", "h3-submit\n")
    control.fsync_directory(backup)
    control.safe_unlink_child(backup, ".pending")


def _publish_video_download(url, clip, *, key, provider, tail=None, bind=None):
    """Publish the download only after any unbound media is backed up and the task is saved."""
    download = comfy.download if provider == "comfyui" else http.download
    if tail is not None:
        control.safe_mkdir_child(clip.parent.parent, clip.parent.name)
    if control._has_symlink_ancestor(clip.parent) or control.is_reparse_or_symlink(clip.parent):
        raise OSError(f"Unsafe video directory: {clip.parent}")
    with tempfile.TemporaryDirectory(prefix=".video-", dir=clip.parent) as staging:
        candidate = Path(staging) / clip.name
        download(url, candidate)
        if bind is not None:
            names = [path.name for path in (clip, tail) if path is not None
                     and control.safe_child_exists(clip.parent, path.name)]
            # The remote task is already accepted. Do not restore old media over
            # its output path, even if binding or publication is interrupted.
            with _protect_submit_media(clip.parent, key, names, submission_unknown=lambda: True) as backup:
                if backup is not None:
                    _mark_submit_backup_committed(backup)
            bind()
        control.publish_staged_regular_file(candidate, clip)


def _restore_backup_media(backup: Path, names: list[str]) -> None:
    for name in names:
        if not os.path.lexists(backup.parent / name) and control.safe_child_exists(backup, name):
            control.move_regular_file(backup / name, backup.parent / name)
    if all(not os.path.lexists(backup / name) for name in names):
        control.fsync_directory(backup.parent)
        control.fsync_directory(backup)
        control.safe_unlink_child(backup, ".pending")
        backup.rmdir()
        control.fsync_directory(backup.parent)


@contextmanager
def _protect_submit_media(media_dir: Path, key: str, names: list[str], *, submission_unknown):
    backup = Path(tempfile.mkdtemp(prefix=".submit-", dir=media_dir)) if names else None
    try:
        if backup is not None:
            control.atomic_write_text_safe(backup / ".pending", f"h3-submit-pending\n{key}\n")
            control.fsync_directory(backup)
            control.fsync_directory(media_dir)
            for name in names:
                control.move_regular_file(media_dir / name, backup / name)
            control.fsync_directory(backup)
            control.fsync_directory(media_dir)
        yield backup
    except BaseException:
        if backup is not None:
            if submission_unknown():
                number = 1 if key == "clip" else int(key) + 1
                print(message("submission_unknown", number=number, path=backup), file=sys.stderr)
            else:
                try:
                    _restore_backup_media(backup, names)
                except OSError as exc:
                    print(message("film_assembly_cleanup_failed", path=backup, detail=exc), file=sys.stderr)
        raise


def _submit_backups(media_dir: Path, *, single: bool = False, key: str | None = None):
    try:
        entries = control.safe_list_children(media_dir)
    except FileNotFoundError:
        return
    for entry in entries:
        if not entry.startswith(".submit-"):
            continue
        backup = media_dir / entry
        try:
            names = control.safe_list_children(backup)
            pending = ".pending" in names
            committed = ".committed" in names
            media_names = [name for name in names if name not in (".pending", ".committed")]
            if committed:
                _, signature = control.safe_read_child_bytes(backup, ".committed", max_bytes=10)
                if signature != b"h3-submit\n":
                    continue
            if key is None and not pending and not media_names:
                yield backup, None, media_names, pending, committed
                continue
            if pending:
                _, marker = control.safe_read_child_bytes(backup, ".pending", max_bytes=64)
                match = re.fullmatch(rb"h3-submit-pending\n(clip|0|[1-9][0-9]{0,17})\n", marker or b"")
                if not match:
                    continue
                target = match[1].decode("ascii")
            elif single:
                target = "clip"
            else:
                match = re.fullmatch(r"seg([1-9][0-9]{0,17})(?:\.mp4|-last\.jpg)", media_names[0]) if media_names else None
                if not match:
                    continue
                target = str(int(match[1]) - 1)
            if single != (target == "clip") or (key is not None and target != key):
                continue
            allowed = {"clip.mp4"} if single else {f"seg{int(target) + 1}.mp4", f"seg{int(target) + 1}-last.jpg"}
            if any(name not in allowed or not control.safe_child_exists(backup, name) for name in media_names):
                continue
            yield backup, target, media_names, pending, committed
        except OSError:
            # Preserve unsafe or unreadable backups for inspection.
            continue


def _remove_submit_backup(backup: Path, names: list[str]) -> None:
    for name in names:
        control.safe_unlink_child(backup, name)
    control.safe_unlink_child(backup, ".committed")
    backup.rmdir()
    control.fsync_directory(backup.parent)


def _recover_submit_backups(media_dir: Path, *, target_status_fn, single: bool = False, key: str | None = None) -> None:
    for backup, target, names, pending, committed in _submit_backups(media_dir, single=single, key=key):
        try:
            if target is None:
                if committed:
                    _remove_submit_backup(backup, names)
                else:
                    backup.rmdir()
                    control.fsync_directory(media_dir)
                continue
            record = target_status_fn(target)
            if record is None:
                continue
            if committed:
                if pending:
                    control.fsync_directory(backup)
                    control.safe_unlink_child(backup, ".pending")
            elif pending:
                if record.get("task"):
                    _mark_submit_backup_committed(backup)
                elif not record.get("submission_unknown"):
                    _restore_backup_media(backup, names)
        except OSError:
            # Interrupted recovery can be retried under the worker lock.
            continue


def _recover_segment_submit_backups(job_dir: Path, key: str | None = None) -> None:
    def target_status(target):
        state, bad = control.safe_read_state_json(job_dir / "state.json", require_dict=True)
        segs = (state or {}).get("segs", {})
        record = segs.get(target, {}) if isinstance(segs, dict) else None
        return record if not bad and isinstance(record, dict) else None

    _recover_submit_backups(job_dir / "clips", target_status_fn=target_status, key=key)


def _retire_submit_backups(clip: Path, *, key: str, duration: float | None = None) -> None:
    try:
        backups = [(backup, names, pending) for backup, _, names, pending, committed in
                   _submit_backups(clip.parent, single=(key == "clip"), key=key) if committed or pending]
        if not backups:
            return
        fd, info = control.open_safe_regular_file(clip.parent, clip.name)
        try:
            if info.st_size <= 0:
                return
            if os.name != "nt":
                control._fsync_fd(fd)
        finally:
            os.close(fd)
        control.fsync_directory(clip.parent)
        verified_duration = duration if duration is not None else media.duration(clip)
        if not math.isfinite(verified_duration) or verified_duration <= 0:
            return
    except (OSError, subprocess.SubprocessError) as exc:
        print(message("film_assembly_cleanup_failed", path=clip, detail=exc), file=sys.stderr)
        return
    for backup, names, pending in backups:
        try:
            if pending:
                _mark_submit_backup_committed(backup)
            _remove_submit_backup(backup, names)
        except OSError as exc:
            print(message("film_assembly_cleanup_failed", path=backup, detail=exc), file=sys.stderr)


def _cleanup_redo_backups(clips: Path) -> None:
    if not clips.is_dir():
        return
    for backup in clips.glob(".redo-*"):
        try:
            if control.is_reparse_or_symlink(backup) or not backup.is_dir():
                continue
            fd, marker = control.open_safe_regular_file(backup, ".committed")
            with os.fdopen(fd, "rb") as signature:
                if time.time() - marker.st_mtime < 86400 or signature.read(10) != b"h3-redo\n":
                    continue
            children = [child for child in backup.iterdir() if child.name != ".committed"]
            if any(not re.fullmatch(r"seg[0-9]+(?:\.mp4|-last\.jpg)", child.name)
                   or not control.safe_child_exists(backup, child.name) for child in children):
                continue
            for child in children:
                control.safe_unlink_child(backup, child.name)
            control.safe_unlink_child(backup, ".committed")
            backup.rmdir()
        except OSError:
            # Unmarked or unrestorable backups require inspection.
            continue


def _read_redo_state_bytes(state_path: Path) -> bytes | None:
    _, raw = control.safe_read_child_bytes(
        state_path.parent, state_path.name, max_bytes=control.effective_state_json_max_bytes(),
    )
    return raw


def _redo_state_token(state: dict | None, keys: list[str]) -> str:
    if state is None:
        return "ABSENT"
    segs = state.get("segs", {})
    relevant = {key: segs.get(key) for key in keys}
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()


def _recover_redo_backups(job_dir: Path, state_path: Path) -> None:
    clips = job_dir / "clips"
    if control._has_symlink_ancestor(clips) or control.is_reparse_or_symlink(clips) or not clips.is_dir():
        return
    for backup in clips.glob(".redo-*"):
        try:
            if control.is_reparse_or_symlink(backup) or not backup.is_dir():
                continue
            names = control.safe_list_children(backup)
            if not names:
                backup.rmdir()
                control.fsync_directory(clips)
                continue
            if ".pending" not in names:
                continue
            if ".committed" in names:
                _, signature = control.safe_read_child_bytes(backup, ".committed", max_bytes=8)
                if signature == b"h3-redo\n":
                    control.fsync_directory(backup)
                    control.safe_unlink_child(backup, ".pending")
                continue
            _, marker = control.safe_read_child_bytes(backup, ".pending", max_bytes=65536)
            media_names = [name for name in names if name != ".pending"]
            matches = [re.fullmatch(r"seg([1-9][0-9]{0,17})(?:\.mp4|-last\.jpg)", name) for name in media_names]
            if not all(matches) or not all(control.safe_child_exists(backup, name) for name in media_names):
                continue
            state, bad = control.safe_read_state_json(state_path, require_dict=True)
            if bad or not isinstance((state or {}).get("segs", {}), dict):
                continue
            legacy = re.fullmatch(rb"h3-redo-pending\n([0-9a-f]{64}|ABSENT)\n", marker or b"")
            if legacy:
                raw = _read_redo_state_bytes(state_path)
                token = hashlib.sha256(raw).hexdigest() if raw is not None else "ABSENT"
                # A changed v1 hash cannot identify which part of the state changed.
                if token.encode("ascii") == legacy[1]:
                    _restore_backup_media(backup, media_names)
                continue
            try:
                transaction = json.loads(marker)
            except (ValueError, TypeError, RecursionError):
                continue
            if not isinstance(transaction, dict) or transaction.get("v") != 2:
                continue
            keys = transaction.get("keys")
            before = transaction.get("before")
            after = transaction.get("after")
            media_keys = {str(int(match[1]) - 1) for match in matches}
            if (not isinstance(keys, list) or not keys or not all(
                isinstance(key, str) and re.fullmatch(r"0|[1-9][0-9]{0,17}", key) for key in keys
            ) or keys != sorted(set(keys)) or not media_keys.issubset(keys)
                    or not isinstance(before, str) or not re.fullmatch(r"[0-9a-f]{64}|ABSENT", before)
                    or ("after" in transaction and (not isinstance(after, str) or not re.fullmatch(r"[0-9a-f]{64}", after)))):
                continue
            token = _redo_state_token(state, keys)
            if before == "ABSENT" and not any(key in (state or {}).get("segs", {}) for key in keys):
                token = "ABSENT"
            if token == before:
                _restore_backup_media(backup, media_names)
            elif after is not None and token == after:
                control.atomic_write_text_safe(backup / ".committed", "h3-redo\n")
                control.fsync_directory(backup)
                control.safe_unlink_child(backup, ".pending")
        except (OSError, RecursionError):
            # An unsafe or unreadable backup must stay available for inspection.
            continue


def invalidate_segments(job: Job, mode: str, redo: list[int] | None, *, defer_all_on_skip: bool = False) -> list[int]:
    """Apply --redo and return the segment numbers preserved for paid task recovery."""
    clips = job.dir / "clips"
    if (control._has_symlink_ancestor(clips) or control.is_reparse_or_symlink(clips)
            or (clips.exists() and not clips.is_dir())):
        raise OSError(f"Unsafe clips directory: {clips}")
    _recover_redo_backups(job.dir, job.file)
    _recover_segment_submit_backups(job.dir)
    _cleanup_redo_backups(clips)
    skipped = []
    invalidated = []
    for k, rec in invalidated_segment_records(job.state["segs"], mode, redo, job_dir=job.dir).items():
        number = int(k) + 1
        if _segment_task_unresolved(job.state["segs"][k], job_dir=job.dir, clip_path=f"clips/seg{number}.mp4"):
            skipped.append(number)
            continue
        invalidated.append((k, rec, number))
    if skipped and defer_all_on_skip:
        return sorted(skipped)
    filenames = [filename for _, _, number in invalidated
                 for filename in (f"seg{number}.mp4", f"seg{number}-last.jpg")
                 if control.safe_child_exists(clips, filename)]
    previous = {key: job.state["segs"][key] for key, _, _ in invalidated}
    if not invalidated:
        return sorted(skipped)
    disk_before, state_bad = control.safe_read_state_json(job.file, require_dict=True)
    if state_bad or not isinstance((disk_before or {}).get("segs", {}), dict):
        raise OSError(message("segment_publication_pending", path=job.file))
    raw_before = _read_redo_state_bytes(job.file)
    if filenames:
        keys = sorted(key for key, _, number in invalidated
                      if f"seg{number}.mp4" in filenames or f"seg{number}-last.jpg" in filenames)
        after = _redo_state_token({"segs": {key: record for key, record, _ in invalidated}}, keys)
        marker = json.dumps({"v": 2, "keys": keys, "before": _redo_state_token(disk_before, keys), "after": after},
                            separators=(",", ":"))
        if len(marker.encode("ascii")) > 65536:
            raise OSError(f"Redo marker exceeds 65536 bytes: {clips}")
    backup = Path(tempfile.mkdtemp(prefix=".redo-", dir=clips)) if filenames else None
    save_started = False
    try:
        if backup is not None:
            control.atomic_write_text_safe(backup / ".pending", marker)
            control.fsync_directory(backup)
            control.fsync_directory(clips)
        for filename in filenames:
            control.move_regular_file(clips / filename, backup / filename)
        if backup is not None:
            control.fsync_directory(backup)
            control.fsync_directory(clips)
        job.state["segs"].update((key, record) for key, record, _ in invalidated)
        save_started = True
        job.save(durable=True)
    except BaseException as save_error:
        restore_error = None
        disk_now, state_bad = control.safe_read_state_json(job.file, require_dict=True) if save_started else (disk_before, False)
        if not state_bad and disk_now != disk_before:
            try:
                if disk_before is None:
                    control.safe_unlink_child(job.dir, job.file.name)
                else:
                    control.atomic_write_bytes_safe(job.file, raw_before)
                control.fsync_directory(job.dir)
            except BaseException as exc:
                # A sync error can happen after the rollback replacement too.
                restore_error = exc
            disk_now, state_bad = control.safe_read_state_json(job.file, require_dict=True)
        if not state_bad and disk_now == disk_before:
            job.state["segs"].update(previous)
            if backup is not None:
                media_restore_failed = False
                for filename in filenames:
                    try:
                        if control.safe_child_exists(backup, filename):
                            control.move_regular_file(backup / filename, clips / filename)
                    except OSError as exc:
                        restore_error = exc
                        media_restore_failed = True
                if not media_restore_failed:
                    try:
                        control.safe_unlink_child(backup, ".pending")
                        backup.rmdir()
                    except OSError as exc:
                        restore_error = exc
        elif not state_bad and disk_now is not None:
            job.state = disk_now
        if restore_error is not None:
            raise save_error from restore_error
        raise
    if backup is not None:
        try:
            control.atomic_write_text_safe(backup / ".committed", "h3-redo\n")
            control.fsync_directory(backup)
            control.safe_unlink_child(backup, ".pending")
            for filename in filenames:
                control.safe_unlink_child(backup, filename)
            control.safe_unlink_child(backup, ".committed")
            backup.rmdir()
        except OSError as exc:
            job.log("[WARN]", message("film_assembly_cleanup_failed", path=backup, detail=exc))
    return sorted(skipped)


_IN_WORKBENCH_RUNNER = threading.local()


@contextmanager
def hold_posix_worker_lock(job_dir: Path):
    """Hold inputs/worker.lock exclusively for the lifetime of a direct CLI run."""
    in_wb = getattr(_IN_WORKBENCH_RUNNER, "active", False) or os.environ.get("H3_WORKBENCH_WORKER") == "1"
    if in_wb:
        yield
        return
    lock_path = job_dir / "inputs" / "worker.lock"
    if os.name == "nt":
        try:
            handle = control.acquire_windows_worker_lock(job_dir, create=True)
        except OSError as exc:
            raise RuntimeError(message("segment_publication_pending", path=lock_path)) from exc
        with handle:
            yield lock_path
        return
    import fcntl

    try:
        fd = control.open_safe_posix_worker_lock(job_dir, create=True)
    except OSError as exc:
        raise RuntimeError(message("segment_publication_pending", path=lock_path)) from exc
    handle = os.fdopen(fd, "r+b")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            raise RuntimeError(message("segment_publication_pending", path=lock_path)) from exc
        control.verify_posix_worker_lock(job_dir, handle.fileno())
        control.write_posix_worker_lock_meta(handle.fileno(), {
            "source": "cli", "pgid": os.getpgrp(), "pid": os.getpid(),
        })
        try:
            yield lock_path
        finally:
            control.clear_posix_worker_lock_meta(handle.fileno())
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


def _workbench_activity_locked(job_dir: Path) -> Path | None:
    in_wb = getattr(_IN_WORKBENCH_RUNNER, "active", False) or os.environ.get("H3_WORKBENCH_WORKER") == "1"
    pending_path = job_dir / "inputs" / "segment-edit.json"
    safe_pending = control.safe_inputs_child(job_dir, "segment-edit.json")
    if safe_pending is None:
        return pending_path
    pending, pending_bad = control.safe_read_json(safe_pending, require_dict=True)
    if pending_bad:
        return pending_path
    if pending and not pending.get("applied"):
        if pending.get("publishing"):
            return pending_path
        revision = pending.get("revision")
        number = pending.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            return pending_path
        staged_file = control.safe_staged_state_path(job_dir, revision)
        if staged_file is None:
            return pending_path
        staged, staged_bad = control.safe_read_state_json(staged_file, require_dict=True)
        if staged_bad:
            return pending_path
        if staged is None and pending.get("generated"):
            return pending_path
        clip_path = f"clips/seg{number}.mp4"
        try:
            has_staged_clip = control.require_nonempty_regular_file(staged_file.parent, clip_path)
            if has_staged_clip and not in_wb:
                return pending_path
        except OSError:
            return pending_path
        if staged is not None:
            staged_segs = staged.get("segs")
            if staged_segs is not None and not isinstance(staged_segs, dict):
                return pending_path
            staged_rec = (staged_segs or {}).get(str(number - 1))
            if staged_rec is not None and not isinstance(staged_rec, dict):
                return pending_path
            rec_dict = staged_rec or {}
            if pending.get("generated") and not rec_dict.get("terminal_failed"):
                return pending_path
            if _segment_task_unresolved(rec_dict, job_dir=staged_file.parent, clip_path=clip_path):
                return pending_path
            if (not in_wb or not rec_dict.get("terminal_failed")) and (
                has_staged_clip or rec_dict.get("file") or rec_dict.get("billing_complete", True) is not True
                or has_prior_billing(rec_dict)
                or any(rec_dict.get(field) is not None for field in ("cny", "coins", "run_s"))
            ):
                return pending_path
        elif has_staged_clip:
            return pending_path
    frame_pending_path = job_dir / "inputs" / "frame-edit.json"
    safe_frame_pending = control.safe_inputs_child(job_dir, "frame-edit.json")
    if safe_frame_pending is None:
        return frame_pending_path
    frame_pending, frame_bad = control.safe_read_json(safe_frame_pending, require_dict=True)
    if frame_bad:
        return frame_pending_path
    if frame_pending and not frame_pending.get("applied"):
        failed = frame_pending.get("task_failed")
        moderated = frame_pending.get("moderation_error")
        if (frame_pending.get("downloaded")
                or (frame_pending.get("submission_unknown") and not frame_pending.get("task"))
                or (frame_pending.get("task") and not frame_pending.get("task_failed") and not frame_pending.get("moderation_error"))):
            return frame_pending_path
        revision = frame_pending.get("revision")
        if revision is not None:
            if not control.valid_revision(revision):
                return frame_pending_path
            try:
                if (control.require_nonempty_regular_file(job_dir, f"inputs/frame-{revision}.png")
                        and (not in_wb or not (failed or moderated))):
                    return frame_pending_path
            except OSError:
                return frame_pending_path
        if in_wb and not (failed or moderated):
            if (has_prior_billing(frame_pending) or frame_pending.get("billing_complete", True) is not True
                    or frame_pending.get("cny") is not None):
                return frame_pending_path
        elif not in_wb:
            if has_prior_billing(frame_pending) or frame_pending.get("billing_complete", True) is not True:
                return frame_pending_path
            charge = frame_pending.get("cny")
            if charge is not None or failed or moderated:
                state, bad = control.safe_read_state_json(job_dir / "state.json", require_dict=True)
                live_frames = (state or {}).get("frames", {})
                key = frame_pending.get("key")
                if bad or not isinstance(live_frames, dict) or not isinstance(key, str):
                    return frame_pending_path
                live = live_frames.get(key)
                if not isinstance(live, dict):
                    return frame_pending_path
                revision = frame_pending.get("revision")
                unconfirmed = live.get("unconfirmed_billing")
                billed_revision = (control.valid_revision(revision) and live.get("billed_edit_revision") == revision
                                   and not (isinstance(unconfirmed, dict) and unconfirmed.get("edit_revision") == revision))
                if charge is not None and not (billed_revision or (
                    frame_pending.get("task") and live.get("billed_task") == frame_pending["task"]
                )):
                    return frame_pending_path
                if moderated and not live.get("moderation_error"):
                    return frame_pending_path
                if failed and not (live.get("task_failed") or live.get("error") or live.get("moderation_error")):
                    return frame_pending_path
    return None


def run(job_dir: Path, film_path: Path | None, mode: str = "shot", redo: list[int] | None = None,
        *, resume_frame_tasks: bool = False, optimize_storyboard: bool = True,
        should_pause=None, drain_only: bool = False, no_assemble: bool = False) -> Path:
    resolved_dir = validated_job_dir(Path(job_dir))
    resolved_dir.mkdir(parents=True, exist_ok=True)
    with hold_posix_worker_lock(resolved_dir):
        return _run_locked(
            resolved_dir, film_path, mode, redo,
            resume_frame_tasks=resume_frame_tasks,
            optimize_storyboard=optimize_storyboard,
            should_pause=should_pause,
            drain_only=drain_only,
            no_assemble=no_assemble,
        )


def _run_locked(job_dir: Path, film_path: Path | None, mode: str = "shot", redo: list[int] | None = None,
        *, resume_frame_tasks: bool = False, optimize_storyboard: bool = True,
        should_pause=None, drain_only: bool = False, no_assemble: bool = False) -> Path:
    drain_only = _is_drain_only(drain_only)
    no_assemble = bool(no_assemble or (drain_only and os.environ.get("H3_WORKBENCH_DRAIN_NO_ASSEMBLE") == "1"))
    _recover_redo_backups(job_dir, job_dir / "state.json")
    _recover_segment_submit_backups(job_dir)
    job = Job(job_dir)
    pause_check = control.make_pause_checker(job.dir, should_pause)
    if pause_check is not None:
        pause_check = _sticky_pause(pause_check, threading.Event())
    if film_path:
        job.state["film_path"] = str(Path(film_path).resolve())
        job.state["mode"] = mode
        job.state["optimize_storyboard"] = bool(optimize_storyboard)
    elif not optimize_storyboard:
        job.state["optimize_storyboard"] = False
    if not job.state.get("film_path"):
        raise SystemExit("新任务要给 --film")
    mode = job.state.get("mode", mode)
    optimize = bool(job.state.get("optimize_storyboard", optimize_storyboard))
    locked_artifact = _workbench_activity_locked(job.dir)
    if locked_artifact is not None:
        raise RuntimeError(message("segment_publication_pending", path=locked_artifact))
    source = Path(job.state["film_path"])
    normalized_times = source == job.dir / "inputs" / "film.json" and source.with_name("request.json").is_file()
    script = preflight.read_script(source)
    candidate = _preflight_candidate(job, source, script=script, normalized_times=normalized_times)
    film = _load_script(script, source, check_images=not drain_only, normalized_times=normalized_times,
                        enforce_limit=not drain_only)
    segs = plan(film["shots"], enforce_limit=not drain_only)
    pics = {s["idx"]: refs(film, s, mode) for s in segs}
    _publish_preflight(job, *candidate, normalized_times=normalized_times)
    paused_at_start = bool(pause_check is not None and pause_check())
    skipped_redo = []
    if (
        redo
        and not drain_only
        and not paused_at_start
        and unaffected_segment_blocker(job, mode, redo, planned_count=len(segs)) is None
        and not (pause_check is not None and pause_check())
    ):
        skipped_redo = invalidate_segments(job, mode, redo, defer_all_on_skip=True)
        if skipped_redo:
            job.log("[WARN]", message("film_redo_deferred", segments=", ".join(map(str, skipped_redo))))
            no_assemble = True
    job.state["t_start"] = time.time()
    job.save()
    job.log("plan", f"{len(segs)} segments", " / ".join(f"{s['seconds']}s·{len(s['shots'])} shots·{len(pics[s['idx']])} pictures" for s in segs))
    for s in segs:
        job.put("segs", str(s["idx"]), pics=[p["kind"] for p in pics[s["idx"]]])
    frame_kw = {}
    if pause_check is not None:
        frame_kw["should_pause"] = pause_check
    if drain_only or skipped_redo:
        frame_kw["drain_only"] = True
    try:
        failures = stage_frames(job, film, segs, pics, resume_tasks=resume_frame_tasks or bool(skipped_redo),
                                optimize_storyboard=optimize, **frame_kw)
    except control.JobPaused:
        if any(_has_inflight_task(job, s) for s in segs):
            stage_generate(job, film, segs, pics, mode, should_pause=pause_check, drain_only=True)
        raise
    if skipped_redo:
        if any(_has_inflight_task(job, s) for s in segs):
            stage_generate(job, film, segs, pics, mode, should_pause=pause_check, drain_only=True)
        raise control.JobPaused(control_path=control.control_file(job.dir))
    if failures:
        if (drain_only or (pause_check is not None and pause_check())) and any(_has_inflight_task(job, s) for s in segs):
            try:
                stage_generate(job, film, segs, pics, mode, should_pause=pause_check, drain_only=True)
            except control.JobPaused:
                if drain_only or (pause_check is not None and pause_check()) or any(_has_inflight_task(job, s) for s in segs):
                    raise
        if drain_only or (pause_check is not None and pause_check()):
            raise control.JobPaused(control_path=control.control_file(job.dir))
        job.log("frames", message("frames_partial", count=len(failures)))
        return job.dir
    if drain_only or (pause_check is not None and pause_check()):
        if any(_has_inflight_task(job, s) for s in segs):
            stage_generate(job, film, segs, pics, mode, should_pause=pause_check, drain_only=True)
        if (
            (pause_check is not None and pause_check())
            or (drain_only and (bool(redo) or no_assemble))
            or not _all_segments_complete(job, segs)
        ):
            raise control.JobPaused(control_path=control.control_file(job.dir))
    else:
        if preexisting_segment_blocker(job, segs) is None:
            prompt_kw = {"should_pause": pause_check} if pause_check is not None else {}
            try:
                stage_prompts(job, film, segs, pics, **prompt_kw)
            except control.JobPaused:
                if any(_has_inflight_task(job, s) for s in segs):
                    stage_generate(job, film, segs, pics, mode, should_pause=pause_check, drain_only=True)
                raise
        if pause_check is not None and pause_check():
            if any(_has_inflight_task(job, s) for s in segs):
                stage_generate(job, film, segs, pics, mode, should_pause=pause_check, drain_only=True)
            raise control.JobPaused(control_path=control.control_file(job.dir))
        gen_kw = {}
        if pause_check is not None:
            gen_kw["should_pause"] = pause_check
        stage_generate(job, film, segs, pics, mode, **gen_kw)
    control.check_pause(job.dir, should_pause=pause_check)
    if no_assemble:
        raise control.JobPaused(control_path=control.control_file(job.dir))
    final = job.dir / "film.mp4"
    job.log("assemble", message("film_assembly_start", count=len(segs)))
    clips = [Path("clips") / f"seg{s['idx'] + 1}.mp4" for s in segs]
    for clip in clips:
        if not control.has_nonempty_regular_file(job.dir, clip):
            raise FileNotFoundError(job.dir / clip)
    media.join([job.dir / clip for clip in clips], final, cleanup_stale=True)
    job.log("assembled", message("film_assembly_done", path=final))
    if not drain_only:
        stage_check(job, film, segs, **frame_kw)
    rep = report(job, film, segs, mode, final)
    job.log("film", final, "report", rep)
    return final
