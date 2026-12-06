"""Turn the CLI's cast/board reference slots into a path-free upload checklist."""
import copy
import os
from pathlib import Path

from h3ref import config, preflight
from .i18n import InputError, message
from .inputs import array, invalid, text, verify_image


def describe_references(script, *, lang="zh-CN", include_preflight=False, environ=None):
    if not isinstance(script, dict):
        if include_preflight:
            raise InputError("film_object_invalid", field="film")
        invalid("film", script, "object")
    if include_preflight:
        shots = script.get("shots")
        if shots is not None and not isinstance(shots, list):
            raise InputError("dialogue_shots_invalid", field="film.shots")
        limit = max(2000, config.max_shots() * 2)
        if isinstance(shots, list) and len(shots) > limit:
            raise InputError("dialogue_references_limit", field="film.shots", actual=len(shots), limit=limit)
    script = copy.deepcopy(script)
    slots = []
    cast = script.get("cast") if script.get("cast") is not None else []
    for index, person in enumerate(array(cast, "film.cast")):
        if not isinstance(person, dict):
            invalid(f"cast[{index}]", person, "object")
        name = text(person.get("name"), f"cast[{index}].name")
        description = text(person.get("look") or "", f"cast[{index}].look", empty=True)
        person.pop("picture", None)
        slots.append({"id": f"cast:{index}", "kind": "cast", "name": name,
                      "description": description, "required": True})
    board = script.get("board")
    if board is not None and not isinstance(board, (str, bool)):
        invalid("film.board", board, "choice")
    script["board"] = True if board else None
    slots.append({"id": "board", "kind": "board", "name": "",
                  "description": text(script.get("setting") or "", "film.setting", empty=True),
                  "required": bool(board)})
    response = {"film": script, "slots": slots}
    if include_preflight:
        result = preflight.inspect_automatic(script, os.environ if environ is None else environ)
        if result["meta"].get("rate_config_fallback"):
            result["warnings"].append({"code": "dialogue_rate_config_fallback", "severity": "warn", "shot": None})
        warnings = [{**warning, "message": preflight.warning_message(warning, lambda key, **values: message(key, lang, **values))}
                    for warning in result["warnings"]]
        response.update(warnings=warnings, preflight_status=result["status"], preflight_meta=result["meta"])
    return response


def bind_references(payload, upload_dir: Path, lang="zh-CN"):
    result = copy.deepcopy(payload)
    described = describe_references(result.get("film"))
    script, slots = described["film"], described["slots"]
    bindings = result.pop("reference_bindings")
    raw_groups = result.pop("reference_groups", None)
    placeholders = result.pop("demo_placeholders", False)
    if not isinstance(bindings, dict):
        invalid("reference_bindings", bindings, "object")
    if not isinstance(placeholders, bool):
        invalid("demo_placeholders", placeholders, "choice")
    known = {slot["id"] for slot in slots}
    cast_ids = {slot["id"] for slot in slots if slot["kind"] == "cast"}
    if any(key not in known for key in bindings):
        invalid("reference_bindings", sorted(set(bindings) - known), "choice")
    slot_to_group_leader: dict[str, str] = {}
    if raw_groups is not None:
        groups = array(raw_groups, "reference_groups")
        seen_members: set[str] = set()
        for g_idx, group in enumerate(groups):
            members = array(group, f"reference_groups[{g_idx}]")
            if len(members) < 2:
                invalid(f"reference_groups[{g_idx}]", members, "choice")
            normalized_members = []
            for m_idx, member in enumerate(members):
                slot_id = text(member, f"reference_groups[{g_idx}][{m_idx}]")
                if slot_id not in cast_ids or slot_id in seen_members:
                    invalid(f"reference_groups[{g_idx}][{m_idx}]", slot_id, "choice")
                seen_members.add(slot_id)
                normalized_members.append(slot_id)
            bound_values = set()
            for m in normalized_members:
                if bindings.get(m) is not None:
                    bindings[m] = text(bindings[m], f"reference_bindings.{m}")
                    bound_values.add(bindings[m])
            if len(bound_values) > 1:
                invalid(f"reference_groups[{g_idx}]", normalized_members, "choice")
            if len(bound_values) == 1:
                shared_id = next(iter(bound_values))
                for m in normalized_members:
                    bindings[m] = shared_id
            leader = normalized_members[0]
            for m in normalized_members:
                slot_to_group_leader[m] = leader
    missing = []
    verified_candidates: set[Path] = set()
    for slot in slots:
        identifier = bindings.get(slot["id"])
        path = None
        if identifier is not None:
            identifier = text(identifier, f"reference_bindings.{slot['id']}")
            candidate = (upload_dir / identifier).resolve()
            if Path(identifier).name != identifier or not candidate.is_relative_to(upload_dir.resolve()) or not candidate.is_file():
                raise InputError("reference_upload_missing", slot=slot["name"] or message("reference_board", lang))
            if candidate not in verified_candidates:
                verify_image(candidate)
                verified_candidates.add(candidate)
            path = str(candidate)
        elif slot["required"]:
            if result.get("demo") is True and placeholders:
                placeholder_slot = slot_to_group_leader.get(slot["id"], slot["id"])
                path = str(upload_dir.parent / "demo-placeholders" / f"{placeholder_slot.replace(':', '-')}.png")
            else:
                missing.append(slot["name"] or message("reference_board", lang))
        if slot["kind"] == "cast":
            script["cast"][int(slot["id"].split(":")[1])]["picture"] = path
        else:
            script["board"] = path
    if missing:
        raise InputError("reference_required", names=", ".join(missing))
    result["film"] = script
    result.pop("film_base_dir", None)
    if placeholders and result.get("demo") is True:
        result["demo_placeholders"] = True
    return result


import math

_PREFILL_FILM_TEXT_FIELDS = ("title", "aspect", "look", "setting", "speech")
_PREFILL_SHOT_TEXT_FIELDS = ("camera", "action", "line", "burned_text", "text")


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except OverflowError:
        return None
    if not math.isfinite(val):
        return None
    return val


def valid_prefill_request(saved, expected_kind) -> bool:
    if not isinstance(saved, dict) or expected_kind not in ("one", "film") or saved.get("kind") != expected_kind:
        return False
    if expected_kind == "film":
        return True
    seconds = _finite_number(saved.get("seconds"))
    aspect = saved.get("aspect")
    return (
        isinstance(saved.get("prompt"), str)
        and seconds is not None and 5 <= seconds <= 15 and int(seconds) == seconds
        and isinstance(aspect, str) and aspect in config.SIZES
    )


def project_prefill(saved, *, lang="zh-CN"):
    """Recursively project supported clone fields, strip all local paths, and emit valid raw timelines."""
    if not isinstance(saved, dict):
        raise InputError("job_prefill_corrupt", detail="request root is not an object")
    kind = saved.get("kind")
    if kind not in ("one", "film"):
        raise InputError("job_prefill_corrupt", detail="invalid kind")
    demo = bool(saved.get("demo", False))
    if kind == "one":
        prompt = saved.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            raise InputError("job_prefill_corrupt", detail="prompt is not a string")
        raw_images = saved.get("images")
        omitted = len([p for p in raw_images if p]) if isinstance(raw_images, list) else 0
        seed = saved.get("seed")
        if isinstance(seed, bool) or not isinstance(seed, int):
            seed = None
        seconds_val = _finite_number(saved.get("seconds", 12))
        seconds = int(seconds_val) if seconds_val is not None else 12
        aspect = saved.get("aspect") if isinstance(saved.get("aspect"), str) else "9:16"
        return {
            "kind": "one",
            "demo": demo,
            "prompt": prompt if prompt is not None else "",
            "seconds": int(seconds),
            "aspect": aspect,
            "seed": seed,
            "check": bool(saved.get("check", False)),
            "images": [],
            "references_omitted": omitted > 0,
            "omitted_reference_count": omitted,
        }

    raw_film = saved.get("film")
    if not isinstance(raw_film, dict):
        raise InputError("job_prefill_corrupt", detail="film is not an object")
    raw_cast = raw_film.get("cast")
    if raw_cast is not None and not isinstance(raw_cast, list):
        raise InputError("job_prefill_corrupt", detail="film.cast is not a list")
    raw_shots = raw_film.get("shots")
    if not isinstance(raw_shots, list):
        raise InputError("job_prefill_corrupt", detail="film.shots is not a list")

    omitted = 0
    projected_cast = []
    groups_by_picture: dict[str, list[str]] = {}
    for index, person in enumerate(raw_cast or []):
        if not isinstance(person, dict):
            raise InputError("job_prefill_corrupt", detail="cast entry is not an object")
        raw_pic = person.get("picture")
        if raw_pic:
            omitted += 1
            if isinstance(raw_pic, str) and raw_pic.strip():
                pic_key = os.path.normcase(os.path.normpath(os.path.expanduser(raw_pic.strip())))
                groups_by_picture.setdefault(pic_key, []).append(f"cast:{index}")
        entry = {}
        if isinstance(person.get("name"), str):
            entry["name"] = person["name"]
        if isinstance(person.get("look"), str):
            entry["look"] = person["look"]
        raw_aliases = person.get("aliases")
        if isinstance(raw_aliases, list):
            entry["aliases"] = [a for a in raw_aliases if isinstance(a, str)]
        projected_cast.append(entry)
    reference_groups = [members for members in groups_by_picture.values() if len(members) >= 2]

    has_board = bool(raw_film.get("board"))
    if has_board:
        omitted += 1

    # Detect cumulative saved timelines exceeding the raw 3600s validator bound.
    needs_relative_times = False
    for shot in raw_shots:
        if isinstance(shot, dict):
            end_val = _finite_number(shot.get("end"))
            if end_val is not None and end_val > 3600:
                needs_relative_times = True
                break

    projected_shots = []
    for shot in raw_shots:
        if not isinstance(shot, dict):
            raise InputError("job_prefill_corrupt", detail="shot entry is not an object")
        item = {}
        start_val = _finite_number(shot.get("start"))
        end_val = _finite_number(shot.get("end"))
        if start_val is not None and end_val is not None:
            if needs_relative_times:
                dur = round(max(0.0, end_val - start_val), 2)
                item["start"] = 0
                item["end"] = min(3600.0, dur)
            else:
                item["start"] = shot["start"]
                item["end"] = shot["end"]
        for field in _PREFILL_SHOT_TEXT_FIELDS:
            if field in shot and isinstance(shot[field], str):
                item[field] = shot[field]
        projected_shots.append(item)

    projected_film = {}
    for field in _PREFILL_FILM_TEXT_FIELDS:
        if field in raw_film and isinstance(raw_film[field], str):
            projected_film[field] = raw_film[field]
    projected_film["board"] = True if has_board else None
    projected_film["cast"] = projected_cast
    projected_film["shots"] = projected_shots

    described = describe_references(projected_film, lang=lang)
    frames_mode = saved.get("frames") if saved.get("frames") in ("shot", "first", "none") else "shot"
    return {
        "kind": "film",
        "demo": demo,
        "demo_placeholders": bool(saved.get("demo_placeholders", False)),
        "frames": frames_mode,
        "optimize_storyboard": bool(saved.get("optimize_storyboard", True)),
        "film": described["film"],
        "slots": described["slots"],
        "reference_groups": reference_groups,
        "references_omitted": omitted > 0,
        "omitted_reference_count": omitted,
    }
