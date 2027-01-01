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
  "texts": {"accent": "#1f7a4d",                                # ข้อความบนจอ (จุดขาย/พาดหัว) เวลาบนไทม์ไลน์ผลลัพธ์ ซ้อนกันได้
            "items": [{"start": 0.3, "end": 3, "text": "บรรทัด 1\\nบรรทัด 2", "style": "hook", "position": "top",
                       "animation": "pop", "sfx": "pop", "point": null}]},   # point = ข้อที่เท่าไรของจุดขายที่ผู้ใช้กรอก (เริ่มที่ 1)
  "sfx": {"volume": 0.6, "items": [{"time": 6.0, "sound": "spray"}]},   # เสียงที่ไม่ผูกกับข้อความ; "user:<id>" = เสียงที่ผู้ใช้อัปโหลด
  "music": {"enabled": true, "volume": 0.25, "fade_in": 1.0, "fade_out": 2.0},
  "notes": "เหตุผลสั้น ๆ"
}
"""
import copy
import json
import logging
import math
import re

from . import client

log = logging.getLogger(__name__)

PLAN_VERSION = 1
TRANSITIONS = ("cut", "fade", "dissolve", "fadeblack", "fadewhite", "wipeleft", "wiperight",
               "slideleft", "slideright", "circleopen", "circleclose")
SUB_POSITIONS = ("bottom", "top")
MAX_SEGMENTS = 100
MAX_SUBTITLES = 300
MAX_SUB_CHARS = 200
# ข้อความบนจอ: ค่า → ชื่อที่แสดงในหน้าแก้แผน (ลักษณะจริงอยู่ใน textfx.py)
TEXT_STYLES = {"hook": "พาดหัว", "point": "จุดขาย (มีพื้นหลัง)", "tag": "ป้ายข้อความ"}
TEXT_POSITIONS = {"top": "บน", "center": "กลาง", "bottom": "ล่าง",
                  "top-left": "บนซ้าย", "center-left": "กลางซ้าย", "bottom-left": "ล่างซ้าย"}
TEXT_ANIMATIONS = {"pop": "เด้งเข้า", "slide-left": "เลื่อนจากซ้าย", "slide-right": "เลื่อนจากขวา",
                   "slide-up": "เลื่อนขึ้น", "fade": "ค่อย ๆ ปรากฏ", "none": "ไม่มี"}
# เสียงเอฟเฟกต์ที่มากับแอป (static/sfx/<ชื่อ>.wav) — เสียงของผู้ใช้อ้างด้วย "user:<id ของ SoundEffect>"
SFX_BUILTIN = {"pop": "ป๊อป", "click": "คลิก", "whoosh": "วูบ (เลื่อนเข้า)", "ding": "ติ๊ง", "sparkle": "ประกาย",
               "spray": "สเปรย์", "impact": "กระแทกทุ้ม"}
USER_SFX = re.compile(r"user:\d{1,18}")
MAX_SFX = 60
MAX_TEXTS = 60
MAX_TEXT_CHARS = 120
MAX_TEXT_LINES = 3
MAX_TEXT_STACK = 4         # ข้อความที่แสดงพร้อมกันในตำแหน่งเดียวกัน
MIN_TEXT_TIME = 0.5
DEFAULT_ACCENT = "#1f7a4d"
MIN_SEGMENT = 0.3          # วินาที — ช่วงที่สั้นกว่านี้ดูเหมือนภาพกระตุก
MAX_TRANSITION = 3.0
PAGE_ROUNDING = 0.51       # Scene.duration ที่หน้าเว็บใช้เป็นวินาทีเต็ม จึงเกินความยาวจริงได้ถึงครึ่งวินาที
SUB_TOLERANCE = 0.02       # ซับที่ชิดกันแล้วปัดทศนิยม อาจทับกันเล็กน้อย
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
        "texts": {
            "type": "object",
            "properties": {
                "accent": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
                "items": {
                    "type": "array", "maxItems": MAX_TEXTS,
                    "items": {"type": "object", "required": ["start", "end", "text"],
                              "properties": {"start": {"type": "number", "minimum": 0}, "end": {"type": "number"},
                                             "text": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT_CHARS},
                                             "style": {"enum": list(TEXT_STYLES)},
                                             "position": {"enum": list(TEXT_POSITIONS)},
                                             "animation": {"enum": list(TEXT_ANIMATIONS)},
                                             "sfx": {"type": ["string", "null"]},
                                             "point": {"type": ["integer", "null"], "minimum": 1}}},
                },
            },
        },
        "sfx": {
            "type": "object",
            "properties": {
                "volume": {"type": "number", "minimum": 0, "maximum": 1},
                "items": {"type": "array", "maxItems": MAX_SFX,
                          "items": {"type": "object", "required": ["time", "sound"],
                                    "properties": {"time": {"type": "number", "minimum": 0}, "sound": {"type": "string"}}}},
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


def _valid_sound(ref) -> bool:
    """รูปแบบถูกต้องเท่านั้น — เสียงของผู้ใช้มีจริงและเป็นเจ้าของหรือไม่ ตรวจใน sfx.unknown_refs"""
    return isinstance(ref, str) and (ref in SFX_BUILTIN or USER_SFX.fullmatch(ref) is not None)


def _validate_sfx(sfx_in, total: float, errors: list[str]) -> dict:
    sfx_in = sfx_in or {}
    if isinstance(sfx_in, list):
        sfx_in = {"items": sfx_in}
    if not isinstance(sfx_in, dict):
        errors.append("sfx must be an object")
        sfx_in = {}
    vol = _num(sfx_in.get("volume", 0.6))
    if vol is None or not 0 <= vol <= 1:
        errors.append("sfx.volume must be 0..1")
    items_in = sfx_in.get("items") or []
    if not isinstance(items_in, list):
        errors.append("sfx.items must be an array")
        items_in = []
    if len(items_in) > MAX_SFX:
        errors.append(f"too many sound effects ({len(items_in)} > {MAX_SFX})")
    items = []
    for i, it in enumerate(items_in[:MAX_SFX]):
        where = f"sfx.items[{i}]"
        t = _num(it.get("time")) if isinstance(it, dict) else None
        if t is None or not 0 <= t < total:
            errors.append(f"{where}.time must be within the video (0..{total:.2f}s)")
        elif not _valid_sound(it.get("sound")):
            errors.append(f"{where}.sound must be one of {', '.join(SFX_BUILTIN)} or a listed user sound")
        else:
            items.append({"time": round(t, 3), "sound": it["sound"]})
    items.sort(key=lambda s: s["time"])
    return {"volume": round(vol or 0, 3), "items": items}


def sound_events(plan: dict) -> list[tuple[float, str]]:
    """เสียงทั้งหมดของแผน (ผูกกับข้อความ + วางเอง) เป็น (เวลา, เสียง) เรียงตามเวลา"""
    events = [(t["start"], t["sfx"]) for t in (plan.get("texts") or {}).get("items") or [] if t.get("sfx")]
    return sorted(events + [(s["time"], s["sound"]) for s in (plan.get("sfx") or {}).get("items") or []])


def _validate_texts(texts_in, total: float, errors: list[str]) -> dict:
    """ตรวจข้อความบนจอ — ต่างจากซับตรงที่ซ้อนเวลากันได้ (เช่น จุดขายขึ้นทีละข้อแล้วค้างไว้)"""
    texts_in = texts_in or {}
    if isinstance(texts_in, list):
        texts_in = {"items": texts_in}
    if not isinstance(texts_in, dict):
        errors.append("texts must be an object")
        texts_in = {}
    accent = texts_in.get("accent") or DEFAULT_ACCENT
    if not isinstance(accent, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        errors.append("texts.accent must be a #rrggbb colour")
        accent = DEFAULT_ACCENT
    items_in = texts_in.get("items") or []
    if not isinstance(items_in, list):
        errors.append("texts.items must be an array")
        items_in = []
    if len(items_in) > MAX_TEXTS:
        errors.append(f"too many texts ({len(items_in)} > {MAX_TEXTS})")
    items = []
    for i, it in enumerate(items_in[:MAX_TEXTS]):
        where = f"texts.items[{i}]"
        if not isinstance(it, dict):
            errors.append(f"{where} must be an object")
            continue
        st, en, text = _num(it.get("start")), _num(it.get("end")), it.get("text")
        if st is None or en is None or not isinstance(text, str):
            errors.append(f"{where} needs numeric start/end and string text")
            continue
        lines = [" ".join(ln.split()) for ln in text.splitlines()]
        lines = [ln for ln in lines if ln]
        text = "\n".join(lines)
        if not text:
            errors.append(f"{where}.text is empty")
            continue
        if len(text) > MAX_TEXT_CHARS or len(lines) > MAX_TEXT_LINES:
            errors.append(f"{where}.text must be at most {MAX_TEXT_CHARS} characters and {MAX_TEXT_LINES} lines")
            continue
        if st < 0 or st >= total:
            errors.append(f"{where}.start must be within the video (0..{total:.2f}s)")
            continue
        en = min(en, total)
        if en - st < MIN_TEXT_TIME - 0.001:
            errors.append(f"{where} must stay on screen for at least {MIN_TEXT_TIME}s before the video ends ({total:.2f}s)")
            continue
        picked = {}
        for key, allowed, default in (("style", TEXT_STYLES, "tag"), ("position", TEXT_POSITIONS, "bottom-left"),
                                      ("animation", TEXT_ANIMATIONS, "fade")):
            value = it.get(key) or default
            if not isinstance(value, str) or value not in allowed:
                errors.append(f"{where}.{key} must be one of {', '.join(allowed)}")
                value = default
            picked[key] = value
        sound = it.get("sfx") or None
        if sound == "none":
            sound = None
        if sound is not None and not _valid_sound(sound):
            errors.append(f"{where}.sfx must be one of {', '.join(SFX_BUILTIN)}, a listed user sound, or null")
            sound = None
        point = it.get("point")
        if point is not None and (isinstance(point, bool) or not isinstance(point, int) or point < 1):
            errors.append(f"{where}.point must be a selling point number (1, 2, ...) or null")
            point = None
        items.append({"start": round(st, 3), "end": round(en, 3), "text": text, **picked, "sfx": sound, "point": point})
    items.sort(key=lambda t: t["start"])
    for i, a in enumerate(items):
        shown = sum(1 for b in items[:i + 1] if b["position"] == a["position"] and b["end"] > a["start"])
        if shown > MAX_TEXT_STACK:
            errors.append(f"more than {MAX_TEXT_STACK} texts at position {a['position']} at {a['start']:g}s")
    return {"accent": accent.lower(), "items": items}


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
        if end - start < MIN_SEGMENT - 0.001:  # 0.7 - 0.4 = 0.29999…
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
        if prev_end - SUB_TOLERANCE <= st < prev_end:
            st = prev_end
        if st < prev_end or en <= st:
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

    normalized["texts"] = _validate_texts(plan.get("texts"), total, errors)
    normalized["sfx"] = _validate_sfx(plan.get("sfx"), total, errors)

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
# แผนที่ผู้ใช้แก้ในหน้าเว็บ: ปรับส่วนที่ไม่พอดีกับช่วงที่เพิ่งแก้ และแปลข้อผิดพลาดเป็นภาษาไทย
# (แผนจาก LLM ไม่ผ่านส่วนนี้ — ส่งข้อผิดพลาดกลับให้ LLM แก้เองใน plan_edit)
# ---------------------------------------------------------------------------
def _short(text) -> str:
    text = " ".join(str(text).split())
    return f"“{text[:30]}…”" if len(text) > 30 else f"“{text}”"


def _part_items(plan, key: str, field: str = "start") -> list[dict] | None:
    """items ของส่วนหนึ่งในแผน — None ถ้ารูปแบบผิด (ปล่อยให้ validate_plan รายงาน)"""
    part = plan.get(key) if isinstance(plan, dict) else None
    items = part.get("items") if isinstance(part, dict) else None
    if isinstance(items, list) and all(isinstance(it, dict) and _num(it.get(field)) is not None for it in items):
        return items
    return None


def _issue(part: str | None, index: int | None, item: dict | None, problem: str, fix: str, field: str = "start") -> dict:
    """ปัญหาหนึ่งข้อที่หน้าแก้แผนแสดง: อยู่ที่ไหน (title), ผิดอะไร (problem), แก้อย่างไร (fix)

    part + index = แถวในแผนที่หน้าเว็บส่งมา, field = ช่องที่ควรแก้ (data-f ของช่อง) — ใช้พาผู้ใช้ไปที่แถว
    """
    item = item or {}
    names = {"segments": "ช่วงวิดีโอ", "subtitles": "ซับ", "texts": "ข้อความบนจอ", "sfx": "เสียงเอฟเฟกต์", "music": "เพลงประกอบ"}
    title = names.get(part, "แผนตัดต่อ")
    if index is not None:
        if part in ("subtitles", "texts") and str(item.get("text") or "").strip():
            title += f" {_short(item['text'])}"
        elif part == "sfx" and _num(item.get("time")) is not None:
            title += f"ที่วินาที {item['time']:g}"
        else:
            title += f"ที่ {index + 1}" if part == "segments" else f"รายการที่ {index + 1}"
        index = item.get("_row", index)  # fit_plan เรียงและตัดรายการออก → ชี้กลับไปแถวที่หน้าเว็บส่งมา
    return {"part": part, "index": index, "field": field, "title": title, "problem": problem, "fix": fix}


def fit_segments(plan, clip_durations: list[float]) -> tuple[dict, list[dict]]:
    """ตัดท้ายช่วงที่เลยความยาวคลิป และย่อทรานซิชันที่ยาวเกินช่วง → (แผนใหม่, สิ่งที่ปรับ ในรูป _issue)"""
    plan, changes = copy.deepcopy(plan), []
    segs = plan.get("segments") if isinstance(plan, dict) else None
    if not isinstance(segs, list) or not all(isinstance(s, dict) for s in segs):
        return plan, changes
    lengths: list[float | None] = []
    for i, s in enumerate(segs):
        clip, start, end = s.get("clip"), _num(s.get("start", 0)), _num(s.get("end", 0))
        if isinstance(clip, bool) or not isinstance(clip, int) or not 0 <= clip < len(clip_durations) or start is None or end is None:
            lengths.append(None)
            continue
        dur = float(clip_durations[clip])
        if "end" not in s:
            end = dur
        elif end > dur > start:
            if end > dur + PAGE_ROUNDING:
                changes.append(_issue("segments", i, s, f"เวลาจบ {end:g} เลยความยาวคลิป ซึ่งยาว {round(dur, 2):g} วินาที",
                                      f"เปลี่ยนเวลาจบเป็น {round(dur, 2):g}", "end"))
            s["end"] = end = dur
        lengths.append(end - start)
    for i in range(1, len(segs)):
        t, a, b = segs[i].get("transition"), lengths[i - 1], lengths[i]
        d = _num(t.get("duration")) if isinstance(t, dict) and t.get("type", "cut") != "cut" else None
        if d and a and b and min(a, b) >= MIN_SEGMENT and d >= min(a, b) - 0.05:
            t["duration"] = round(min(a, b) / 2, 2)
            changes.append(_issue("segments", i, segs[i], f"ทรานซิชัน {d:g} วินาที ยาวเกินช่วงที่ติดกัน ซึ่งยาวแค่ {round(min(a, b), 2):g} วินาที",
                                  f"ลดทรานซิชันเหลือ {t['duration']:g} วินาที", "tdur"))
    return plan, changes


def fit_plan(plan, clip_durations: list[float]) -> tuple[dict, list[dict]]:
    """ปรับแผนที่ผู้ใช้แก้ให้พอดีกับไทม์ไลน์ใหม่: fit_segments + เรียงซับ + เอาส่วนที่อยู่หลังวิดีโอจบออก

    คืน (แผนใหม่ที่ยังต้องผ่าน validate_plan, สิ่งที่ปรับในรูป _issue — ว่าง = ไม่มีอะไรที่ผู้ใช้ต้องรู้)
    raise PlanError ถ้าช่วงวิดีโอเองยังผิด (คำนวณความยาวไม่ได้)
    """
    plan, changes = fit_segments(plan, clip_durations)
    if not isinstance(plan, dict):
        raise PlanError(["plan must be a JSON object"])
    total = timeline_duration(validate_plan({"segments": plan.get("segments")}, clip_durations))
    after_end = f"วิดีโอใหม่ยาว {round(total, 2):g} วินาที"

    subs, texts, sounds = _part_items(plan, "subtitles"), _part_items(plan, "texts"), _part_items(plan, "sfx", "time")
    for items in (subs, texts, sounds):
        for i, it in enumerate(items or []):
            it["_row"] = i
    if subs:
        subs.sort(key=lambda it: it["start"])  # เพิ่มซับแทรกกลางได้โดยไม่ต้องเรียงแถวเอง
        for it in [it for it in subs if it["start"] >= total]:
            changes.append(_issue("subtitles", it["_row"], it, f"เริ่มวินาที {it['start']:g} แต่{after_end}", "เอาซับนี้ออก"))
            subs.remove(it)
        for a, b in zip(subs, subs[1:]):
            end = _num(a.get("end"))
            if end is not None and a["start"] < b["start"] < end:
                if end - b["start"] > SUB_TOLERANCE:
                    changes.append(_issue("subtitles", a["_row"], a, f"จบวินาที {end:g} ทับกับซับ {_short(b.get('text'))} ที่เริ่มวินาที {b['start']:g}",
                                          f"เปลี่ยนเวลาจบเป็น {b['start']:g}", "end"))
                a["end"] = b["start"]
    for it in [it for it in texts or [] if it["start"] > total - MIN_TEXT_TIME]:
        changes.append(_issue("texts", it["_row"], it, f"เริ่มวินาที {it['start']:g} แต่{after_end} (ข้อความต้องอยู่บนจออย่างน้อย {MIN_TEXT_TIME} วินาที)",
                              "เอาข้อความนี้ออก"))
        texts.remove(it)
    for it in [it for it in sounds or [] if it["time"] >= total]:
        changes.append(_issue("sfx", it["_row"], it, f"อยู่หลังวิดีโอจบ เพราะ{after_end}", "เอาเสียงนี้ออก", "time"))
        sounds.remove(it)
    return plan, changes


# ข้อผิดพลาดของ validate_plan เป็นภาษาอังกฤษเพราะส่งกลับให้ LLM — ส่วนนี้แปลข้อที่ผู้ใช้ทำให้เกิดได้จากตัวแก้แผน
# (รูปแบบ, ช่องที่ควรแก้, ผิดอะไร, แก้อย่างไร) — {0} {1} = กลุ่มที่จับได้จากรูปแบบ
_THAI_PROBLEMS = [(re.compile(row[0]), *row[1:]) for row in (
    (r"is shorter than .*\(start (\S+), end (\S+)\)", "end", "ตั้งแต่วินาที {0} ถึง {1} สั้นเกินไป หรือเวลาจบอยู่ก่อนเวลาเริ่ม",
     f"ตั้งเวลาจบให้มากกว่าเวลาเริ่มอย่างน้อย {MIN_SEGMENT} วินาที หรือลบช่วงนี้"),
    (r"exceeds clip \d+ duration (\S+)", "start", "เวลาเลยความยาวของคลิป ซึ่งยาว {0} วินาที",
     "ตั้งเวลาเริ่มและจบให้อยู่ระหว่าง 0 ถึง {0} หรือเลือกคลิปอื่น"),
    (r"transition\.duration .*too long", "tdur", "ทรานซิชันยาวเกินช่วงที่ติดกัน", "ลดความยาวทรานซิชัน หรือเปลี่ยนเป็น cut"),
    (r"transition\.duration must", "tdur", "ความยาวทรานซิชันใช้ไม่ได้", f"ใส่ค่าระหว่าง 0 ถึง {MAX_TRANSITION:g} วินาที"),
    (r"must have end > start", "end", "เวลาจบอยู่ก่อนเวลาเริ่ม หรือเริ่มพร้อมกับซับอื่น",
     "ตั้งเวลาจบให้มากกว่าเวลาเริ่ม และอย่าให้ซับสองอันเริ่มพร้อมกัน"),
    (r"starts after .*\((\S+)s\)|must be within the video \(0\.\.(\S+)s\)", "start", "อยู่นอกความยาวของวิดีโอ", "ตั้งเวลาให้อยู่ในวิดีโอ หรือลบแถวนี้"),
    (r"start must be >= 0", "start", "เวลาเริ่มติดลบ", "ตั้งเวลาเริ่มเป็น 0 ขึ้นไป"),
    (r"must stay on screen", "end", "แสดงสั้นเกินไป หรือเวลาจบอยู่ก่อนเวลาเริ่ม", f"ตั้งเวลาจบให้มากกว่าเวลาเริ่มอย่างน้อย {MIN_TEXT_TIME} วินาที"),
    (r"characters and", "text", "ข้อความยาวเกินไป", f"ย่อให้ไม่เกิน {MAX_TEXT_CHARS} ตัวอักษรและ {MAX_TEXT_LINES} บรรทัด"),
    (r"is longer than", "text", "ข้อความยาวเกินไป", f"ย่อให้ไม่เกิน {MAX_SUB_CHARS} ตัวอักษร หรือแบ่งเป็นสองแถว"),
    (r"^too many segments", "", "มีช่วงวิดีโอมากเกินไป", f"ลบให้เหลือไม่เกิน {MAX_SEGMENTS} ช่วง"),
    (r"^too many subtitles", "", "มีซับมากเกินไป", f"ลบให้เหลือไม่เกิน {MAX_SUBTITLES} รายการ"),
    (r"^too many texts", "", "มีข้อความบนจอมากเกินไป", f"ลบให้เหลือไม่เกิน {MAX_TEXTS} รายการ"),
    (r"^too many sound", "", "มีเสียงเอฟเฟกต์มากเกินไป", f"ลบให้เหลือไม่เกิน {MAX_SFX} รายการ"),
    (r"^subtitles\.font_size", "font_size", "ขนาดตัวอักษรใช้ไม่ได้", "ใส่ค่าระหว่าง 12 ถึง 72"),
    (r"^sfx\.volume", "volume", "ความดังใช้ไม่ได้", "ใส่ค่าระหว่าง 0 ถึง 1"),
    (r"^music\.volume", "volume", "ความดังใช้ไม่ได้", "ใส่ค่าระหว่าง 0 ถึง 1"),
    (r"^music\.fade", "fade", "Fade in หรือ Fade out ใช้ไม่ได้", "ใส่ค่าระหว่าง 0 ถึง 10 วินาที"),
)]


def thai_problems(errors: list[str], plan=None) -> list[dict]:
    """ข้อผิดพลาดของ validate_plan(plan) เป็น _issue ที่ผู้ใช้หาแถวเจอ — ข้อที่ไม่รู้จักคงข้อความเดิมไว้"""
    out = []
    for e in errors:
        stack = re.match(r"more than \d+ texts at position (\S+) at (\S+)s", e)
        if stack:
            items = _part_items(plan, "texts") or []
            index = next((i for i, it in enumerate(items)
                          if f"{round(it['start'], 3):g}" == stack[2] and (it.get("position") or "bottom-left") == stack[1]), None)
            out.append(_issue("texts", index, items[index] if index is not None else None,
                              f"ที่วินาที {stack[2]} มีข้อความตำแหน่ง{TEXT_POSITIONS[stack[1]]}พร้อมกันเกิน {MAX_TEXT_STACK} ข้อความ",
                              "ย้ายบางข้อความไปตำแหน่งอื่น หรือให้ข้อความก่อนหน้าจบเร็วขึ้น", "position"))
            continue
        row = re.match(r"(segments|subtitles|texts|sfx)(?:\.items)?\[(\d+)\]", e)
        part = row[1] if row else next((p for p in ("segments", "subtitles", "texts", "sfx", "music") if e.startswith(p)), None)
        index, item = int(row[2]) if row else None, None
        if row and isinstance(plan, dict):
            items = plan.get(part)
            items = items.get("items") if isinstance(items, dict) else items
            if isinstance(items, list) and index < len(items) and isinstance(items[index], dict):
                item = items[index]
        for pattern, field, problem, fix in _THAI_PROBLEMS:
            m = pattern.search(e)
            if m:
                out.append(_issue(part, index, item, problem.format(*m.groups()), fix.format(*m.groups()),
                                  "time" if part == "sfx" and row else field))
                break
        else:
            out.append(_issue(part, index, item, e, "แก้ค่าในส่วนนี้ หรือลบแล้วเพิ่มใหม่"))
    return out


def sound_problems(plan: dict, missing: set[str]) -> list[dict]:
    """แถวในแผนที่ใช้เสียงซึ่งถูกลบไปแล้ว (missing มาจาก sfx.sound_paths)"""
    found = [_issue(part, i, it, "ใช้เสียงเอฟเฟกต์ที่ถูกลบไปแล้ว", fix, "sound")
            for part, field, key, fix in (("texts", "start", "sfx", "เลือกเสียงอื่น หรือเลือก “ไม่มีเสียง”"),
                                          ("sfx", "time", "sound", "เลือกเสียงอื่น หรือลบแถวนี้"))
            for i, it in enumerate(_part_items(plan, part, field) or []) if it.get(key) in missing]
    # แผนที่เขียนเองผ่าน API ส่ง items เป็น array ตรง ๆ ได้ จึงอาจหาแถวไม่เจอ แต่ยังต้องปฏิเสธ
    return found or ([_issue("sfx", None, None, "ใช้เสียงเอฟเฟกต์ที่ถูกลบไปแล้ว", "เลือกเสียงอื่นหรือเอาออก")] if missing else [])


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
    f"- texts are designed on-screen graphics, separate from subtitles: a hook at the start, product selling points, a "
    f"product tag or call to action. Times are on the OUTPUT timeline and may overlap: to build a list, start points one "
    f"after another at the same position and end them together (max {MAX_TEXT_STACK} at once; they stack automatically). "
    f"Keep each one short (ideally under 25 characters per line, max {MAX_TEXT_LINES} lines) and on screen at least 1.5s. "
    "Thai has no spaces between words, so put \\n at a word boundary where a line should break.\n"
    "- style: hook = big headline, point = selling point on a coloured box, tag = product name or small caption. "
    "accent is the box colour: match the product or brand if known.\n"
    "- text position: center and center-left sit in the middle of the frame and cover the speaker's face or the product, so "
    "use them only when the brief asks for the middle or the shot has nothing important there. Put the hook at top, and "
    "selling points, tags and captions at bottom-left or bottom (they stack above the subtitles). A caption that stays for "
    "the whole video, such as an ad or AI disclosure, goes at bottom-left.\n"
    "- NEVER invent product claims, prices, ingredients or results. When selling points are listed, every text with style "
    "point must shorten exactly one of them without changing its meaning, and set `point` to its number. When none are "
    "listed, only use claims written in the brief. Text that the brief dictates must be kept word for word.\n"
    "- if the brief gives no selling points and does not ask for on-screen text, leave texts.items empty.\n"
    f"- sound effects: a text's `sfx` plays when that text appears; sfx.items are for moments in the picture (`time` on the "
    f"OUTPUT timeline). Built-in sounds: {', '.join(SFX_BUILTIN)}; user sounds, when listed, use their id. Be subtle: a few "
    "well-placed sounds, never two at the same moment, volume 0.3-0.7. Follow the brief when it asks for specific sounds "
    "or for none.\n"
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
        if c.get("speech"):
            line += f"; actual speech with times in this clip: {c['speech']}"
        lines.append(line)
    return "\n".join(lines)


def build_user_prompt(clips: list[dict], brief: str = "", target_duration: float | None = None,
                      language: str = "th", has_music: bool = False, selling_points: list[str] | None = None,
                      user_sounds: dict[str, str] | None = None, speech_subtitles: bool = False) -> str:
    lang = client.LANG_NAME.get(language, language or "Thai")
    parts = [f"Source clips:\n{_clip_lines(clips)}",
             f"Total source footage: {sum(float(c['duration']) for c in clips):.2f}s",
             f"Subtitle and on-screen text language: {lang}",
             f"Background music track available: {'yes' if has_music else 'no (set music.enabled=false)'}"]
    if target_duration:
        parts.append(f"Target output duration: about {float(target_duration):.0f}s")
    if speech_subtitles:
        parts.append("Subtitles will be generated automatically from the actual speech, timed to your cuts: leave "
                     "subtitles.items empty (you may still set position and font_size). Do not cut in the middle of a spoken "
                     "phrase; use the speech times to choose cut points.")
    if user_sounds:
        parts.append("User sounds (id: name):\n" + "\n".join(f"- {ref}: {name}" for ref, name in user_sounds.items()))
    if selling_points:
        parts.append("Product selling points from the user (the only claims allowed in style point texts):\n"
                     + "\n".join(f"{n}. {s}" for n, s in enumerate(selling_points, 1)))
    parts.append(f"Editing brief from the user (may be Thai): {brief.strip() or 'Make it engaging and polished.'}")
    return "\n".join(parts)


def split_selling_points(text: str) -> list[str]:
    """ช่องจุดขาย: หนึ่งบรรทัดต่อหนึ่งข้อ — ตัดเลขข้อ/ขีดนำหน้าที่ผู้ใช้พิมพ์มาเอง"""
    points = (re.sub(r"^\s*(?:[-*•]+|\d{1,2}[.)](?!\d))\s*", "", ln).strip() for ln in text.splitlines())
    return [p for p in points if p]


def _check_points(plan: dict, selling_points: list[str]) -> None:
    """ข้อความจุดขายที่ AI ร่างต้องอ้างข้อที่ผู้ใช้กรอกจริง (ผู้ใช้แก้เองภายหลังไม่ถูกตรวจส่วนนี้)"""
    errors = []
    for i, it in enumerate(plan["texts"]["items"]):
        if not selling_points:
            it["point"] = None
        elif (it["point"] or 0) > len(selling_points) or (it["style"] == "point" and not it["point"]):
            errors.append(f"texts.items[{i}].point must be the number (1..{len(selling_points)}) of the user's selling "
                          "point it shortens; remove the text if it does not come from that list")
    if errors:
        raise PlanError(errors)


def _check_sounds(plan: dict, user_sounds: dict[str, str]) -> None:
    unknown = {ref for _, ref in sound_events(plan) if ref not in SFX_BUILTIN and ref not in user_sounds}
    if unknown:
        raise PlanError([f"unknown sound {ref}: use a built-in sound or a listed user sound id" for ref in sorted(unknown)])


def plan_edit(api_key: str, model: str, clips: list[dict], brief: str = "", *, target_duration: float | None = None,
              language: str = "th", has_music: bool = False, style_block: str = "", attempts: int = 2,
              selling_points: list[str] | None = None, user_sounds: dict[str, str] | None = None,
              speech_subtitles=None) -> dict:
    """ขอแผนตัดต่อจาก LLM แล้วตรวจ — ถ้าไม่ผ่าน ส่งรายการข้อผิดพลาดกลับไปให้แก้ (สูงสุด `attempts` รอบ)

    clips: [{"duration": float, "description": str, "narration": str}, ...] เรียงตาม index
    style_block: ข้อความสไตล์การตัดต่อเฉพาะผู้ใช้ (ไม่บังคับ, ~800 ตัวอักษร) — แทรกใน system prompt
    speech_subtitles: ฟังก์ชัน plan → รายการซับจากคำพูดจริง (stt.speech_subtitles) ใช้แทนซับที่ LLM เขียน
    คืนแผนที่ผ่าน validate_plan แล้ว; raise PlanError / ValueError ถ้าไม่สำเร็จ
    """
    if not clips:
        raise ValueError("ไม่มีคลิปให้ตัดต่อ")
    durations = [float(c["duration"]) for c in clips]
    system = SYSTEM_PROMPT + json.dumps(PLAN_SCHEMA, separators=(",", ":"))
    if style_block.strip():
        system += "\n\nThis user's editing preferences (follow unless the brief says otherwise):\n" + style_block.strip()[:800]
    user = build_user_prompt(clips, brief, target_duration, language, has_music, selling_points, user_sounds,
                             speech_subtitles is not None)
    last_err: PlanError | None = None
    for attempt in range(max(1, attempts)):
        prompt = user
        if last_err is not None:
            prompt += ("\n\nYour previous plan was rejected by the validator. Fix ALL of these problems and return the "
                       "full corrected plan:\n- " + "\n- ".join(last_err.errors[:20]))
        raw = client._chat_json(api_key, model, system, prompt)
        try:
            if speech_subtitles is not None and isinstance(raw, dict) and isinstance(raw.get("subtitles"), dict):
                raw["subtitles"].pop("items", None)
            plan = validate_plan(raw, durations)
            if speech_subtitles is not None:
                plan["subtitles"]["items"] = speech_subtitles(plan)
            _check_points(plan, selling_points or [])
            _check_sounds(plan, user_sounds or {})
        except PlanError as e:
            log.info("edit plan attempt %s rejected: %s", attempt + 1, e.errors)
            last_err = e
            continue
        if not has_music:
            plan["music"]["enabled"] = False
        return plan
    raise last_err
