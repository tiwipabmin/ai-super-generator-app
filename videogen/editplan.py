"""Auto-edit: ให้ LLM (ผ่าน OpenRouter) วางแผนตัดต่อเป็น JSON → ตรวจกับ schema → media.render_plan ทำตามแผนด้วย ffmpeg

รูปแบบแผน (EDIT PLAN, version 1) — เวลาทั้งหมดเป็นวินาที:
{
  "version": 1,
  "segments": [                              # เรียงตามลำดับที่จะเล่น (สลับลำดับ/ใช้คลิปซ้ำ/ข้ามคลิปได้)
    {"clip": 0, "start": 0.0, "end": 4.5,    # ตัดช่วงจากคลิปต้นฉบับ (index ของคลิป)
     "transition": {"type": "cut", "duration": 0}}   # ทรานซิชัน "เข้าสู่" ช่วงนี้จากช่วงก่อนหน้า
  ],
  "subtitles": {"burn": true, "position": "bottom", "font_size": 28,
                "items": [{"start": 0.0, "end": 2.5, "text": "..."}]},   # เวลาบนไทม์ไลน์ผลลัพธ์
  "music": {"enabled": true, "volume": 0.25, "fade_in": 1.0, "fade_out": 2.0},
  "notes": "เหตุผลสั้น ๆ"
}
"""
import json
import logging
import math

from . import client

log = logging.getLogger(__name__)

PLAN_VERSION = 1
TRANSITIONS = ("cut", "fade", "dissolve", "fadeblack", "fadewhite", "wipeleft", "wiperight",
               "slideleft", "slideright", "circleopen", "circleclose")
SUB_POSITIONS = ("bottom", "top")
MAX_SEGMENTS = 100
MAX_SUBTITLES = 300
MAX_SUB_CHARS = 200
MIN_SEGMENT = 0.3          # วินาที — ช่วงที่สั้นกว่านี้ดูเหมือนภาพกระตุก
MAX_TRANSITION = 3.0
EDGE_TOLERANCE = 0.05      # LLM มักปัดเลขเกินความยาวคลิปเล็กน้อย → ยอมแล้วตัดให้พอดี


class PlanError(ValueError):
    """แผนตัดต่อไม่ผ่านการตรวจ — .errors เป็นรายการปัญหาทั้งหมด (ส่งกลับให้ LLM แก้ได้)"""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("แผนตัดต่อไม่ถูกต้อง: " + "; ".join(errors[:5]) + (" …" if len(errors) > 5 else ""))


# JSON Schema (draft 2020-12) — ใช้บอก LLM และเป็นเอกสาร; การตรวจจริงทำใน validate_plan
# (ตรวจเชิงความหมายด้วย เช่น end ไม่เกินความยาวคลิป ซึ่ง JSON Schema ทำไม่ได้)
PLAN_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["segments"],
    "properties": {
        "version": {"const": PLAN_VERSION},
        "segments": {
            "type": "array", "minItems": 1, "maxItems": MAX_SEGMENTS,
            "items": {
                "type": "object", "required": ["clip", "start", "end"],
                "properties": {
                    "clip": {"type": "integer", "minimum": 0},
                    "start": {"type": "number", "minimum": 0},
                    "end": {"type": "number", "exclusiveMinimum": 0},
                    "transition": {
                        "type": "object",
                        "properties": {"type": {"enum": list(TRANSITIONS)},
                                       "duration": {"type": "number", "minimum": 0, "maximum": MAX_TRANSITION}},
                    },
                },
            },
        },
        "subtitles": {
            "type": "object",
            "properties": {
                "burn": {"type": "boolean"},
                "position": {"enum": list(SUB_POSITIONS)},
                "font_size": {"type": "integer", "minimum": 12, "maximum": 72},
                "items": {
                    "type": "array", "maxItems": MAX_SUBTITLES,
                    "items": {"type": "object", "required": ["start", "end", "text"],
                              "properties": {"start": {"type": "number", "minimum": 0}, "end": {"type": "number"},
                                             "text": {"type": "string", "minLength": 1, "maxLength": MAX_SUB_CHARS}}},
                },
            },
        },
        "music": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}, "volume": {"type": "number", "minimum": 0, "maximum": 1},
                           "fade_in": {"type": "number", "minimum": 0, "maximum": 10},
                           "fade_out": {"type": "number", "minimum": 0, "maximum": 10}},
        },
        "notes": {"type": "string"},
    },
}


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def segment_length(seg: dict) -> float:
    return seg["end"] - seg["start"]


def timeline_duration(plan: dict) -> float:
    """ความยาวผลลัพธ์ = ผลรวมช่วง − ส่วนที่ทับกันจากทรานซิชัน"""
    segs = plan["segments"]
    return sum(segment_length(s) for s in segs) - sum(s["transition"]["duration"] for s in segs[1:])


def validate_plan(plan, clip_durations: list[float]) -> dict:
    """ตรวจแผนเทียบกับคลิปที่มีจริง แล้วคืนแผนฉบับ normalize (เติมค่าเริ่มต้น, ปัดทศนิยม)

    clip_durations[i] = ความยาว (วินาที) ของคลิป i
    raise PlanError พร้อมรายการปัญหาทั้งหมดถ้าไม่ผ่าน
    """
    errors: list[str] = []
    if not isinstance(plan, dict):
        raise PlanError(["plan must be a JSON object"])
    if plan.get("version", PLAN_VERSION) != PLAN_VERSION:
        errors.append(f"version must be {PLAN_VERSION}")

    segs_in = plan.get("segments")
    if not isinstance(segs_in, list) or not segs_in:
        raise PlanError(errors + ["segments must be a non-empty array"])
    if len(segs_in) > MAX_SEGMENTS:
        errors.append(f"too many segments ({len(segs_in)} > {MAX_SEGMENTS})")

    segments = []
    for i, s in enumerate(segs_in[:MAX_SEGMENTS]):
        where = f"segments[{i}]"
        if not isinstance(s, dict):
            errors.append(f"{where} must be an object")
            continue
        clip = s.get("clip")
        if isinstance(clip, bool) or not isinstance(clip, int) or not 0 <= clip < len(clip_durations):
            errors.append(f"{where}.clip must be an integer 0..{len(clip_durations) - 1}")
            continue
        dur = float(clip_durations[clip])
        start, end = _num(s.get("start", 0)), _num(s.get("end", dur))
        if start is None or end is None:
            errors.append(f"{where}.start/end must be numbers")
            continue
        if start < 0:
            errors.append(f"{where}.start must be >= 0")
            continue
        if end > dur + EDGE_TOLERANCE:
            errors.append(f"{where}.end {end:g} exceeds clip {clip} duration {dur:g}")
            continue
        end = min(end, dur)
        if end - start < MIN_SEGMENT:
            errors.append(f"{where} is shorter than {MIN_SEGMENT}s (start {start:g}, end {end:g})")
            continue

        t_in = s.get("transition") or {}
        if not isinstance(t_in, dict):
            errors.append(f"{where}.transition must be an object")
            continue
        t_type = t_in.get("type", "cut")
        if t_type not in TRANSITIONS:
            errors.append(f"{where}.transition.type must be one of {', '.join(TRANSITIONS)}")
            continue
        t_dur = _num(t_in.get("duration", 0 if t_type == "cut" else 0.5))
        if t_dur is None or not 0 <= t_dur <= MAX_TRANSITION:
            errors.append(f"{where}.transition.duration must be 0..{MAX_TRANSITION}")
            continue
        if t_type == "cut" or i == 0:
            t_type, t_dur = "cut", 0.0  # ช่วงแรกไม่มีอะไรให้ต่อ
        elif t_dur == 0:
            t_type = "cut"
        segments.append({"clip": clip, "start": round(start, 3), "end": round(end, 3),
                         "transition": {"type": t_type, "duration": round(t_dur, 3)}})

    # ทรานซิชันต้องสั้นกว่าทั้งสองช่วงที่ซ้อนกัน (xfade ต้องมีภาพทั้งสองฝั่ง)
    for i in range(1, len(segments)):
        t = segments[i]["transition"]["duration"]
        if t and t >= min(segment_length(segments[i - 1]), segment_length(segments[i])) - 0.05:
            errors.append(f"segments[{i}].transition.duration {t:g} is too long for the neighbouring segments")

    if errors:
        raise PlanError(errors)
    normalized = {"version": PLAN_VERSION, "segments": segments}
    total = timeline_duration(normalized)

    subs_in = plan.get("subtitles") or {}
    if isinstance(subs_in, list):  # LLM บางตัวส่งมาแค่ array ของ items
        subs_in = {"items": subs_in}
    if not isinstance(subs_in, dict):
        errors.append("subtitles must be an object")
        subs_in = {}
    position = subs_in.get("position", "bottom")
    if position not in SUB_POSITIONS:
        errors.append("subtitles.position must be top or bottom")
    font_size = subs_in.get("font_size", 28)
    if isinstance(font_size, bool) or not isinstance(font_size, (int, float)) or not 12 <= font_size <= 72:
        errors.append("subtitles.font_size must be 12..72")
        font_size = 28
    items = []
    items_in = subs_in.get("items") or []
    if not isinstance(items_in, list):
        errors.append("subtitles.items must be an array")
        items_in = []
    if len(items_in) > MAX_SUBTITLES:
        errors.append(f"too many subtitles ({len(items_in)} > {MAX_SUBTITLES})")
    prev_end = 0.0
    for i, it in enumerate(items_in[:MAX_SUBTITLES]):
        where = f"subtitles.items[{i}]"
        if not isinstance(it, dict):
            errors.append(f"{where} must be an object")
            continue
        st, en, text = _num(it.get("start")), _num(it.get("end")), it.get("text")
        if st is None or en is None or not isinstance(text, str):
            errors.append(f"{where} needs numeric start/end and string text")
            continue
        text = " ".join(text.split())  # ไม่ให้ขึ้นบรรทัด/อักขระควบคุมแปลก ๆ หลุดเข้า SRT
        if not text:
            errors.append(f"{where}.text is empty")
            continue
        if len(text) > MAX_SUB_CHARS:
            errors.append(f"{where}.text is longer than {MAX_SUB_CHARS} characters")
            continue
        if st < prev_end - 0.01 or en <= st:
            errors.append(f"{where} must have end > start and not overlap the previous subtitle")
            continue
        if st >= total:
            errors.append(f"{where} starts after the video ends ({total:.2f}s)")
            continue
        en = min(en, total)
        items.append({"start": round(st, 3), "end": round(en, 3), "text": text})
        prev_end = en
    normalized["subtitles"] = {"burn": bool(subs_in.get("burn", True)), "position": position,
                               "font_size": int(font_size), "items": items}

    music_in = plan.get("music") or {}
    if not isinstance(music_in, dict):
        errors.append("music must be an object")
        music_in = {}
    vol = _num(music_in.get("volume", 0.25))
    fi = _num(music_in.get("fade_in", 1.0))
    fo = _num(music_in.get("fade_out", 2.0))
    if vol is None or not 0 <= vol <= 1:
        errors.append("music.volume must be 0..1")
    if fi is None or not 0 <= fi <= 10 or fo is None or not 0 <= fo <= 10:
        errors.append("music.fade_in/fade_out must be 0..10")
    normalized["music"] = {"enabled": bool(music_in.get("enabled", True)), "volume": round(vol or 0, 3),
                           "fade_in": round(fi or 0, 3), "fade_out": round(fo or 0, 3)}
    normalized["notes"] = str(plan.get("notes") or "")[:1000]

    if errors:
        raise PlanError(errors)
    return normalized


def default_plan(clip_durations: list[float], music_volume: float = 0.25) -> dict:
    """แผนพื้นฐาน = ต่อทุกคลิปเต็มความยาวแบบ cut (พฤติกรรมเดิมของ media.stitch)"""
    return validate_plan({
        "segments": [{"clip": i, "start": 0, "end": d} for i, d in enumerate(clip_durations)],
        "music": {"volume": music_volume, "fade_in": 1.0, "fade_out": 2.0},
        "subtitles": {"items": []},
    }, clip_durations)


# ---------------------------------------------------------------------------
# LLM planner
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = (
    "You are a professional video editor. You receive a list of source clips (index, duration, what each clip shows, "
    "optional narration) and an editing brief. Produce an edit plan that makes the best finished video: tighten "
    "weak openings/endings by trimming, choose the most engaging order, use transitions sparingly (mostly cuts; "
    "soft transitions for time/mood changes), add short readable subtitles when they help (the narration, "
    "key messages or a call to action) in the language requested, and decide whether background music fits.\n"
    "Rules:\n"
    "- segments play in array order; each takes [start, end) seconds from source clip `clip`. You may drop or reuse clips.\n"
    f"- every segment is at least {MIN_SEGMENT}s; end never exceeds that clip's duration.\n"
    "- transition describes how a segment enters from the previous one; the first segment is always a cut. "
    "A transition overlaps both neighbours, so its duration must be shorter than both segments.\n"
    "- subtitle times are on the OUTPUT timeline (after trims and transitions), sorted, non-overlapping, "
    f"at most {MAX_SUB_CHARS} characters each, 1.2-5 seconds on screen.\n"
    "Respond with ONLY a JSON object (no markdown) matching this JSON Schema:\n"
)


def _clip_lines(clips: list[dict]) -> str:
    lines = []
    for i, c in enumerate(clips):
        line = f"- clip {i}: duration {float(c['duration']):.2f}s"
        if c.get("description"):
            line += f"; shows: {c['description'].strip()[:600]}"
        if c.get("narration"):
            line += f"; narration: \"{c['narration'].strip()[:400]}\""
        lines.append(line)
    return "\n".join(lines)


def build_user_prompt(clips: list[dict], brief: str = "", target_duration: float | None = None,
                      language: str = "th", has_music: bool = False) -> str:
    lang = client.LANG_NAME.get(language, language or "Thai")
    parts = [f"Source clips:\n{_clip_lines(clips)}",
             f"Total source footage: {sum(float(c['duration']) for c in clips):.2f}s",
             f"Subtitle language: {lang}",
             f"Background music track available: {'yes' if has_music else 'no (set music.enabled=false)'}"]
    if target_duration:
        parts.append(f"Target output duration: about {float(target_duration):.0f}s")
    parts.append(f"Editing brief from the user (may be Thai): {brief.strip() or 'Make it engaging and polished.'}")
    return "\n".join(parts)


def plan_edit(api_key: str, model: str, clips: list[dict], brief: str = "", *, target_duration: float | None = None,
              language: str = "th", has_music: bool = False, style_block: str = "", attempts: int = 2) -> dict:
    """ขอแผนตัดต่อจาก LLM แล้วตรวจ — ถ้าไม่ผ่าน ส่งรายการข้อผิดพลาดกลับไปให้แก้ (สูงสุด `attempts` รอบ)

    clips: [{"duration": float, "description": str, "narration": str}, ...] เรียงตาม index
    style_block: ข้อความสไตล์การตัดต่อเฉพาะผู้ใช้ (ไม่บังคับ, ~800 ตัวอักษร) — แทรกใน system prompt
    คืนแผนที่ผ่าน validate_plan แล้ว; raise PlanError / ValueError ถ้าไม่สำเร็จ
    """
    if not clips:
        raise ValueError("ไม่มีคลิปให้ตัดต่อ")
    durations = [float(c["duration"]) for c in clips]
    system = SYSTEM_PROMPT + json.dumps(PLAN_SCHEMA, separators=(",", ":"))
    if style_block.strip():
        system += "\n\nThis user's editing preferences (follow unless the brief says otherwise):\n" + style_block.strip()[:800]
    user = build_user_prompt(clips, brief, target_duration, language, has_music)
    last_err: PlanError | None = None
    for attempt in range(max(1, attempts)):
        prompt = user
        if last_err is not None:
            prompt += ("\n\nYour previous plan was rejected by the validator. Fix ALL of these problems and return the "
                       "full corrected plan:\n- " + "\n- ".join(last_err.errors[:20]))
        raw = client._chat_json(api_key, model, system, prompt)
        try:
            plan = validate_plan(raw, durations)
        except PlanError as e:
            log.info("edit plan attempt %s rejected: %s", attempt + 1, e.errors)
            last_err = e
            continue
        if not has_music:
            plan["music"]["enabled"] = False
        return plan
    raise last_err
