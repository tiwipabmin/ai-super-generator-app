"""ถอดเสียงพูดในคลิป (speech-to-text ผ่าน OpenRouter) → ซับไตเติลที่ตรงกับคำพูดจริง

AI ถอดเสียงคืนคำพร้อมเวลา "ในคลิปต้นฉบับ" แล้ว Python เป็นคนย้ายเวลาไปบนไทม์ไลน์ที่ตัดต่อแล้ว (place_speech)
ไม่ให้ LLM วางแผนคำนวณเวลาหรือพิมพ์คำพูดเอง — กันซับคลาดและคำเพี้ยน

เพิ่มวิธีใหม่ (เช่น โมเดลบนเซิร์ฟเวอร์): เพิ่มใน METHODS แล้วแยกทางใน transcribe_scene
"""
import base64
import json
import logging
import math
import os
import re
import tempfile
import unicodedata

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from chat.openrouter import _error_message, _headers

from . import editplan, media
from .models import ClipTranscript, Scene, VideoProject

log = logging.getLogger(__name__)

# usd_per_second ใช้แสดงราคาโดยประมาณเท่านั้น (ราคาหน้า OpenRouter ธ.ค. 2026) — ค่าจริงมาจาก usage.cost ในคำตอบ
METHODS = {
    "accurate": {"label": "แม่นยำ", "hint": "งานที่จะโพสต์จริง", "model": settings.STT_ACCURATE_MODEL,
                 "usd_per_second": 0.000056},
    "economy": {"label": "ประหยัด", "hint": "ร่างแรกหรือคลิปจำนวนมาก", "model": settings.STT_ECONOMY_MODEL,
                "usd_per_second": 0.000008},
}
DEFAULT_METHOD = "accurate"
LANGUAGES = {"th": "ไทย", "en": "อังกฤษ", "auto": "ตรวจอัตโนมัติ"}

CHUNK_SECONDS = 300        # OpenRouter ตัดที่ 60 วินาทีต่อคำขอ → ส่งเสียงทีละไม่เกิน 5 นาที
SILENCE_DB = -50.0         # เสียงดังสุดต่ำกว่านี้ = ไม่มีเสียงพูด (ไม่ต้องเสียเงินถอด และกันโมเดลแต่งคำจากความเงียบ)
PAUSE = 0.6                # เว้นเกินนี้ = ขึ้นซับใหม่
MAX_LINE_SECONDS = 4.5
MIN_LINE_SECONDS = 0.8


class SttError(ValueError):
    pass


def width(text: str) -> int:
    """จำนวนตัวอักษรที่กินความกว้าง (ไม่นับสระบน/ล่างและวรรณยุกต์ไทย)"""
    return sum(1 for ch in text if unicodedata.category(ch) not in ("Mn", "Me", "Cf"))


# ---------------------------------------------------------------------------
# ถอดเสียง
# ---------------------------------------------------------------------------
def _max_volume(path: str) -> float:
    err = media._run(["-i", path, "-vn", "-af", "volumedetect", "-f", "null", "-"], timeout=300).stderr.decode("utf-8", "replace")
    m = re.search(r"max_volume: (-?[\d.]+|-inf) dB", err)
    return float(m.group(1)) if m else -math.inf


def _request(api_key: str, model: str, audio: bytes, language: str) -> dict:
    body = {"model": model, "input_audio": {"data": base64.b64encode(audio).decode(), "format": "mp3"},
            "response_format": "verbose_json", "timestamp_granularities": ["word", "segment"]}
    if language != "auto":
        body["language"] = language
    try:
        r = requests.post(f"{settings.OPENROUTER_BASE_URL}/audio/transcriptions", headers=_headers(api_key), json=body,
                          timeout=(15, 120))
    except requests.RequestException as e:
        raise SttError(f"เชื่อมต่อ OpenRouter ไม่ได้: {e}") from e
    if r.status_code != 200:
        raise SttError(f"ถอดเสียงด้วย {model} ไม่สำเร็จ: {_error_message(r)}")
    try:
        data = r.json()
    except ValueError as e:
        raise SttError("คำตอบจากบริการถอดเสียงอ่านไม่ได้") from e
    if not isinstance(data, dict):
        raise SttError("คำตอบจากบริการถอดเสียงอ่านไม่ได้")
    return data


def _timed(rows, key: str) -> list[tuple[float, float, str]]:
    out = []
    for w in rows if isinstance(rows, list) else []:
        if not isinstance(w, dict) or w.get("type") == "audio_event":
            continue
        st, en, text = editplan._num(w.get("start")), editplan._num(w.get("end")), w.get(key)
        if st is not None and en is not None and isinstance(text, str) and text.strip():
            out.append((st, max(en, st), text))
    return out


def to_units(data: dict) -> list[dict]:
    """คำตอบของโมเดล → [{"start", "end", "text"}] ที่ต่อ text กันแล้วได้ข้อความเดิม (รวมช่องว่าง)

    ใช้คำทีละคำถ้าหาเจอในข้อความเต็ม — บางโมเดลหั่นคำไทยกลางตัวอักษร จึงถอยไปใช้ segment
    """
    full = data.get("text") if isinstance(data.get("text"), str) else ""
    words = _timed(data.get("words"), "word")
    units, pos, missed = [], 0, 0
    for st, en, word in words:
        at = full.find(word.strip(), pos)
        if at < 0 or at - pos > 40:
            missed += 1
            continue
        if units:
            units[-1]["text"] += full[pos:at]
        pos = at + len(word.strip())
        units.append({"start": st, "end": en, "text": full[at:pos]})
    if units and missed <= len(words) * 0.05:
        units[-1]["text"] += full[pos:]
        return units
    units = []
    for st, en, text in _timed(data.get("segments"), "text"):
        parts = re.findall(r"\S+\s*", text.strip() + " ")  # แบ่งเวลาตามสัดส่วนตัวอักษรระหว่างช่องว่าง
        total, done = sum(len(p) for p in parts), 0
        for p in parts:
            a, done = done, done + len(p)
            units.append({"start": st + (en - st) * a / total, "end": st + (en - st) * done / total, "text": p})
    if not units and full.strip():
        raise SttError("โมเดลถอดเสียงนี้ไม่ส่งเวลาของคำพูดมาด้วย จึงทำซับไม่ได้ — เลือกวิธีถอดเสียงอื่น")
    return units


def transcribe_file(api_key: str, model: str, path: str, language: str) -> tuple[list[dict], float]:
    """→ (คำพร้อมเวลาในคลิป, ค่าใช้จ่าย USD)"""
    info = media.probe(path)
    if not info["has_audio"] or _max_volume(path) < SILENCE_DB:
        return [], 0.0
    duration = info["duration"] or 0
    if duration > settings.STT_MAX_CLIP_SECONDS:
        raise SttError(f"คลิปยาวเกิน {settings.STT_MAX_CLIP_SECONDS // 60} นาที — ตัดให้สั้นลงก่อนถอดเสียง")
    units, cost = [], 0.0
    with tempfile.TemporaryDirectory() as tmp:
        for k in range(max(1, math.ceil(duration / CHUNK_SECONDS))):
            offset, out = k * CHUNK_SECONDS, os.path.join(tmp, f"{k}.mp3")
            p = media._run(["-y", "-ss", str(offset), "-t", str(CHUNK_SECONDS), "-i", os.path.abspath(path), "-vn", "-ac", "1",
                            "-ar", "16000", "-b:a", "64k", out], timeout=300)
            if p.returncode != 0 or not os.path.exists(out):
                raise SttError("ดึงเสียงจากคลิปไม่สำเร็จ")
            with open(out, "rb") as fh:
                data = _request(api_key, model, fh.read(), language)
            units += [{"start": round(u["start"] + offset, 3), "end": round(u["end"] + offset, 3), "text": u["text"]}
                      for u in to_units(data)]
            usage = data.get("usage")
            cost += editplan._num(usage.get("cost") if isinstance(usage, dict) else None) or 0
    return units, cost


def cached(scenes: list[Scene], method: str, language: str) -> dict[int, ClipTranscript]:
    """ผลถอดเสียงที่มีแล้วของคลิปไฟล์ปัจจุบัน (สร้างฉากใหม่/เปลี่ยนโมเดล = ต้องถอดใหม่)"""
    files = {s.pk: s.file.name for s in scenes}
    rows = ClipTranscript.objects.filter(scene__in=scenes, model=METHODS[method]["model"], language=language)
    return {t.scene_id: t for t in rows if t.file_name == files[t.scene_id]}


def transcribe_scene(api_key: str, scene: Scene, method: str, language: str) -> tuple[ClipTranscript, bool]:
    """→ (ผลถอดเสียง, เพิ่งถอดใหม่หรือไม่)"""
    hit = cached([scene], method, language).get(scene.pk)
    if hit:
        return hit, False
    model = METHODS[method]["model"]
    units, cost = transcribe_file(api_key, model, scene.file.path, language)
    row, _ = ClipTranscript.objects.update_or_create(
        scene=scene, model=model, language=language,
        defaults={"file_name": scene.file.name, "units": units, "cost": cost})
    return row, True


# ---------------------------------------------------------------------------
# คำพูด → ซับบนไทม์ไลน์ที่ตัดต่อแล้ว
# ---------------------------------------------------------------------------
def group_lines(units: list[dict], max_chars: int) -> list[dict]:
    """รวมคำเป็นบรรทัดซับ: ขึ้นบรรทัดใหม่เมื่อเว้นจังหวะ ยาวเกิน หรือจบประโยค"""
    lines: list[dict] = []
    fresh = True
    for u in units:
        cur = lines[-1] if lines else None
        if (fresh or width(cur["text"] + u["text"].rstrip()) > max_chars or u["start"] - cur["end"] > PAUSE
                or u["end"] - cur["start"] > MAX_LINE_SECONDS):
            lines.append({"start": u["start"], "end": u["end"], "text": u["text"]})
        else:
            cur["text"] += u["text"]
            cur["end"] = u["end"]
        text = lines[-1]["text"]
        # ภาษาไทยเว้นวรรคระหว่างวลี → ตัดที่ช่องว่างเมื่อบรรทัดยาวพอแล้ว ดีกว่าไปตัดกลางวลีตอนชนขีดจำกัด
        fresh = text.rstrip().endswith((".", "?", "!", "…")) or (text[-1:].isspace() and width(text) >= max_chars * 0.6)
    return lines


def place_speech(plan: dict, units_by_clip: dict[int, list[dict]], max_chars: int) -> list[dict]:
    """ซับจากคำพูดของแต่ละช่วงในแผน (แผนผ่าน validate_plan แล้ว) — คำที่ถูกตัดออกจากคลิปไม่ขึ้นซับ"""
    items, offset = [], 0.0
    for i, seg in enumerate(plan["segments"]):
        if i:
            offset -= seg["transition"]["duration"]
        kept = [{**u, "start": max(u["start"], seg["start"]), "end": min(u["end"], seg["end"])}
                for u in units_by_clip.get(seg["clip"], [])
                if seg["start"] <= (u["start"] + u["end"]) / 2 < seg["end"]]
        items += [{"start": ln["start"] - seg["start"] + offset, "end": ln["end"] - seg["start"] + offset,
                   "text": " ".join(ln["text"].split())[:editplan.MAX_SUB_CHARS]} for ln in group_lines(kept, max_chars)]
        offset += editplan.segment_length(seg)
    items = [it for it in items if it["text"]]
    items.sort(key=lambda it: it["start"])
    out: list[dict] = []
    for i, it in enumerate(items):
        start = max(it["start"], out[-1]["end"] if out else 0.0)
        limit = min(items[i + 1]["start"], offset) if i + 1 < len(items) else offset
        end = max(it["end"], min(start + MIN_LINE_SECONDS, limit))  # คำสั้น ๆ ค้างให้อ่านทัน ถ้าไม่ชนบรรทัดถัดไป
        end = min(end, offset)
        if end - start >= 0.15:
            out.append({"start": round(start, 3), "end": round(end, 3), "text": it["text"]})
    return out[:editplan.MAX_SUBTITLES]


def line_chars(size: tuple[int | None, int | None], font_size: int) -> int:
    """ตัวอักษรต่อบรรทัดที่พอดีความกว้างจอ — libass ไม่ตัดบรรทัดภาษาไทยให้ (font_size = px ที่ความสูง 720)"""
    w, h = size[0] or 1280, size[1] or 720
    return max(10, min(42, int(0.9 * w / (font_size * h / 720 * 0.45))))


def speech_subtitles(plan: dict, scenes: list[Scene], transcripts: dict[int, ClipTranscript]) -> list[dict]:
    info = media.probe(scenes[plan["segments"][0]["clip"]].file.path)
    chars = line_chars((info["width"], info["height"]), plan["subtitles"]["font_size"])
    return place_speech(plan, {i: transcripts[s.pk].units for i, s in enumerate(scenes) if s.pk in transcripts}, chars)


def speech_text(units: list[dict]) -> str:
    """บทพูดพร้อมเวลาสำหรับ prompt วางแผนตัดต่อ"""
    return " ".join(f"[{ln['start']:.1f}-{ln['end']:.1f}] {' '.join(ln['text'].split())}" for ln in group_lines(units, 60))


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _bad(msg, status=400):
    return JsonResponse({"error": msg}, status=status)


def parse_options(req: dict) -> tuple[str, str]:
    method, language = req.get("method") or DEFAULT_METHOD, req.get("language") or "th"
    if not isinstance(method, str) or method not in METHODS:
        raise SttError("ไม่รู้จักวิธีถอดเสียงนี้")
    if not isinstance(language, str) or language not in LANGUAGES:
        raise SttError("ไม่รองรับภาษานี้")
    return method, language


def _json(request) -> dict:
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        req = None
    if not isinstance(req, dict):
        raise SttError("invalid json")
    return req


@login_required
@require_POST
def api_transcribe(request, pk):
    """ถอดเสียงทีละคลิป (หน้าเว็บเรียกวนทุกคลิปเพื่อแสดงความคืบหน้า) — ถอดแล้วใช้ผลเดิม ไม่เสียเงินซ้ำ"""
    scene = get_object_or_404(Scene, pk=pk, project__user=request.user)
    if not request.user.can_use_paid_models:
        return _bad("ถอดเสียงได้เฉพาะบัญชี Pro / Admin", 403)
    if scene.status != Scene.Status.COMPLETED or not scene.file:
        return _bad("คลิปนี้ยังไม่เสร็จ")
    api_key = request.user.profile.api_key
    if not api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key")
    try:
        method, language = parse_options(_json(request))
        row, fresh = transcribe_scene(api_key, scene, method, language)
    except media.FFmpegMissing as e:
        return _bad(str(e), 500)
    except SttError as e:
        return _bad(str(e))
    return JsonResponse({"ok": True, "text": "".join(u["text"] for u in row.units), "cost": row.cost if fresh else 0, "fresh": fresh})


@login_required
@require_POST
def api_speech_subtitles(request, pk):
    """{"plan", "method", "language"} → ซับจากคำพูดตามช่วงที่ตัดในแผน (ใช้หลังผู้ใช้แก้ช่วงในตัวแก้แผน)"""
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    if not request.user.can_use_paid_models:
        return _bad("ถอดเสียงได้เฉพาะบัญชี Pro / Admin", 403)
    try:
        req = _json(request)
        method, language = parse_options(req)
        scenes = [s for s in p.scenes.all() if s.status == Scene.Status.COMPLETED and s.file]
        durations = [media.probe(s.file.path)["duration"] or float(s.duration) for s in scenes]
        plan = req.get("plan")
        if isinstance(plan, dict):  # ซับ/ข้อความเดิมอาจไม่พอดีกับช่วงที่เพิ่งแก้ — ใช้แค่ช่วงกับขนาดตัวอักษร
            subs = plan.get("subtitles")
            plan = {"segments": plan.get("segments"),
                    "subtitles": {"font_size": subs.get("font_size", 28) if isinstance(subs, dict) else 28}}
        plan = editplan.validate_plan(editplan.fit_segments(plan, durations)[0], durations)
        transcripts = cached(scenes, method, language)
        used = {scenes[s["clip"]].pk for s in plan["segments"]}
        if used - transcripts.keys():
            return _bad("ยังถอดเสียงไม่ครบทุกคลิปในแผน")
        items = speech_subtitles(plan, scenes, transcripts)
    except media.FFmpegMissing as e:
        return _bad(str(e), 500)
    except editplan.PlanError as e:
        return JsonResponse({"error": "ช่วงวิดีโอในแผนยังไม่ถูกต้อง แก้จุดเหล่านี้ก่อน",
                             "problems": editplan.thai_problems(e.errors, plan)}, status=400)
    except SttError as e:
        return _bad(str(e))
    return JsonResponse({"ok": True, "items": items})
