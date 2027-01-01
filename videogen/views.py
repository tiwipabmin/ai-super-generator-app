import json
import logging
import os
import re
import tempfile
import zipfile

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from chat import openrouter
from chat.views import _fallback_free_model

from . import client, editplan, media, sfx, stt
from .models import EditPlan, PostCaption, RenderedVideo, Scene, SceneVersion, SoundEffect, VideoProject, close_applied_plans
from .worker import compose_prompt

logger = logging.getLogger(__name__)

IMAGE_MAGIC = {b"\x89PNG": "png", b"\xff\xd8\xff": "jpg", b"RIFF": "webp"}


def _helper_model(user) -> str:
    """โมเดลของตัวช่วย AI (ช่วยคิด prompt, แก้ฉาก, คำอธิบาย, แปล) — Member ใช้ได้เฉพาะโมเดลฟรี"""
    default = user.profile.default_model
    if user.can_use_paid_models:
        return default or "openrouter/auto"
    if default and openrouter.is_free_model(default):
        return default
    return _fallback_free_model()


def _edit_plan_forbidden(user):
    """AI Auto-edit (วางแผน/สั่งใช้แผน) เปิดให้เฉพาะบัญชีที่ใช้โมเดลเสียเงินได้ — คืน response 403 หรือ None"""
    if user.can_use_paid_models:
        return None
    return _bad(f"บัญชีประเภท {user.get_role_display()} ใช้ AI Auto-edit ไม่ได้ — ติดต่อผู้ดูแลเพื่ออัปเกรดเป็น Pro", 403)


def _sidebar(user):
    return user.video_projects.only("id", "title", "status", "mode", "seen")[:80]


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@login_required
def index(request):
    prefill = None
    src = request.GET.get("from")
    if src and src.isdigit():
        p = VideoProject.objects.filter(pk=src, user=request.user).first()
        if p and not p.is_upload_only:
            prefill = {
                "mode": p.mode, "title": p.title, "idea": p.idea, "model": p.model, "config": p.config,
                "style_guide": p.style_guide, "music_prompt": p.music_prompt,
                "scenes": [{"prompt": s.prompt, "narration": s.narration} for s in p.scenes.all() if not s.is_upload],
            }
    return render(request, "videogen/create.html", {
        "projects": _sidebar(request.user),
        "has_api_key": request.user.profile.has_api_key,
        "helper_model": _helper_model(request.user),
        "prefill": prefill,
        "max_scenes": settings.VIDEO_MAX_SCENES,
    })


@login_required
def project_detail(request, pk):
    project = get_object_or_404(VideoProject, pk=pk, user=request.user)
    if not project.is_active and not project.seen:
        project.seen = True
        project.save(update_fields=["seen"])
    scenes = list(project.scenes.prefetch_related("versions"))
    t = 0
    for s in scenes:  # ช่วงเวลาของแต่ละคลิปในวิดีโอรวม (คลิปอัปโหลดยาวไม่เท่ากัน)
        s.t0, t = t, t + s.duration
        s.t1 = t
    return render(request, "videogen/project.html", {
        "project": project,
        "scenes": scenes,
        "renders": project.renders.select_related("project", "edit_plan"),
        "has_uploads": any(s.is_upload for s in scenes),
        "upload_exts": ",".join(settings.VIDEO_UPLOAD_EXTS),
        "upload_max_files": settings.VIDEO_UPLOAD_MAX_FILES,
        "projects": _sidebar(request.user),
        "voice": (project.config or {}).get("audio_mode") == "voice",
        "ar_css": ((project.config or {}).get("aspect_ratio") or "16:9").replace(":", " / "),
        "captions": _latest_captions(project),
        "autoedit": _autoedit_context(request.user, project, scenes),
    })


def _autoedit_context(user, project: VideoProject, scenes: list[Scene]) -> dict:
    """ข้อมูลสำหรับส่วน "ตัดต่อด้วย AI" ในหน้างาน (ส่งให้ static/js/autoedit.js ผ่าน json_script)"""
    done = [s for s in scenes if s.status == Scene.Status.COMPLETED and s.file]
    plans = list(project.edit_plans.all()[:20])
    return {
        "allowed": user.can_use_paid_models,
        "has_api_key": user.profile.has_api_key,
        "clips": [{"scene_id": s.pk, "duration": float(s.duration),
                   "transcribe_url": reverse("videogen:api_transcribe", args=[s.pk]),
                   "label": f"{'คลิป' if s.is_upload else 'ฉาก'} {s.index + 1}"} for s in done],
        "applied_id": (project.config or {}).get("edit_plan_id") if (project.config or {}).get("edit_plan") else None,
        "has_plan": bool((project.config or {}).get("edit_plan")),
        "plans": [pl.as_dict() for pl in plans],
        "transitions": list(editplan.TRANSITIONS),
        "text_styles": editplan.TEXT_STYLES, "text_positions": editplan.TEXT_POSITIONS,
        "text_animations": editplan.TEXT_ANIMATIONS, "text_accent": editplan.DEFAULT_ACCENT,
        "sounds": sfx.sound_list(user),
        "stt_methods": {k: {"label": m["label"], "hint": m["hint"], "usd_per_second": m["usd_per_second"]}
                        for k, m in stt.METHODS.items()},
        "stt_languages": stt.LANGUAGES,
        "stt_method": user.profile.stt_method if user.profile.stt_method in stt.METHODS else stt.DEFAULT_METHOD,
    }


def _slug(title: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\s]+', "-", (title or "video").strip())[:60].strip("-")
    return s or "video"


# ---------------------------------------------------------------------------
# Files (รองรับ HTTP Range เพื่อให้เลื่อนดูวิดีโอได้)
# ---------------------------------------------------------------------------
def _ranged_response(request, path: str, content_type: str, download_name: str | None):
    size = os.path.getsize(path)
    rng = request.headers.get("Range", "")
    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    if m and (m.group(1) or m.group(2)):
        start = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2)))
        end = int(m.group(2)) if m.group(1) and m.group(2) else size - 1
        end = min(end, size - 1)
        if start > end:
            resp = HttpResponse(status=416)
            resp["Content-Range"] = f"bytes */{size}"
            return resp
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(end - start + 1)
        resp = HttpResponse(data, status=206, content_type=content_type)
        resp["Content-Range"] = f"bytes {start}-{end}/{size}"
        resp["Content-Length"] = str(len(data))
    else:
        resp = FileResponse(open(path, "rb"), content_type=content_type,
                            as_attachment=bool(download_name), filename=download_name or os.path.basename(path))
    resp["Accept-Ranges"] = "bytes"
    resp["Cache-Control"] = "private, max-age=3600"
    return resp


@login_required
@require_GET
def file_view(request, kind, pk):
    if kind == "scene":
        obj = get_object_or_404(Scene, pk=pk, project__user=request.user)
        if obj.is_upload:
            ext = os.path.splitext(obj.file.name)[1] if obj.file else ".mp4"
            f, ctype, name = obj.file, media.video_content_type(obj.file.name or ""), f"{_slug(obj.project.title)}-clip{obj.index + 1:02d}{ext}"
        else:
            f, ctype, name = obj.file, "video/mp4", f"{_slug(obj.project.title)}-scene{obj.index + 1:02d}-v{obj.version}.mp4"
    elif kind == "version":
        obj = get_object_or_404(SceneVersion, pk=pk, scene__project__user=request.user)
        f, ctype, name = obj.file, "video/mp4", f"{_slug(obj.scene.project.title)}-scene{obj.scene.index + 1:02d}-v{obj.version}.mp4"
    elif kind in ("render", "poster"):
        obj = get_object_or_404(RenderedVideo, pk=pk, project__user=request.user)
        if kind == "render":
            f, ctype, name = obj.file, "video/mp4", f"{_slug(obj.project.title)}-full-v{obj.version}.mp4"
        else:
            f, ctype, name = obj.poster, "image/jpeg", None
    elif kind == "sfx":
        obj = get_object_or_404(SoundEffect, pk=pk, user=request.user)
        f, ctype, name = obj.file, "audio/wav", f"{_slug(obj.name)}.wav"
    else:
        obj = get_object_or_404(VideoProject, pk=pk, user=request.user)
        if kind == "final":
            f, ctype, name = obj.final_file, "video/mp4", f"{_slug(obj.title)}-full.mp4"
        elif kind == "music":
            f = obj.music_file
            ext = os.path.splitext(f.name)[1].lstrip(".") if f else "mp3"
            ctype, name = {"mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg"}.get(ext, "audio/mpeg"), f"music-{obj.pk}.{ext}"
        elif kind == "frame":
            f, ctype, name = obj.first_frame, "image/png", None
        else:
            raise Http404
    if not f or not os.path.exists(f.path):
        raise Http404
    return _ranged_response(request, f.path, ctype, name if request.GET.get("download") == "1" else None)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@login_required
@require_GET
def api_models(request):
    try:
        models = client.get_video_models(force=request.GET.get("refresh") == "1")
    except requests.RequestException as e:
        return JsonResponse({"error": f"โหลดรายชื่อโมเดลไม่ได้: {e}"}, status=502)
    return JsonResponse({
        "models": models,
        "music_models": client.get_music_models(),
        "can_use_paid": request.user.can_use_paid_models,
        "role": request.user.get_role_display(),
    })


@login_required
@require_POST
def api_assist(request):
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "invalid json"}, status=400)
    if not (req.get("idea") or "").strip():
        return JsonResponse({"error": "กรุณาอธิบายไอเดียวิดีโอก่อน"}, status=400)
    api_key = request.user.profile.api_key
    if not api_key:
        return JsonResponse({"error": "ยังไม่ได้ตั้งค่า OpenRouter API Key"}, status=400)
    try:
        result = client.assist(api_key, _helper_model(request.user), req)
    except (ValueError, requests.RequestException) as e:
        return JsonResponse({"error": str(e)}, status=502)
    return JsonResponse({"ok": True, "helper_model": _helper_model(request.user), **result})


def _bad(msg, status=400):
    return JsonResponse({"error": msg}, status=status)


@login_required
@require_POST
def api_create(request):
    user = request.user
    try:
        data = json.loads(request.POST.get("data") or "{}")
    except json.JSONDecodeError:
        return _bad("ข้อมูลไม่ถูกต้อง")
    if not user.profile.has_api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key — ไปที่หน้า ตั้งค่า")
    model = client.find_video_model(data.get("model", ""))
    if model is None:
        return _bad("ไม่พบโมเดลวิดีโอนี้")
    if not user.can_use_paid_models:
        return _bad(f"บัญชีประเภท {user.get_role_display()} ใช้ Video Generator ไม่ได้ (ไม่มีโมเดลวิดีโอฟรี) — ติดต่อผู้ดูแลเพื่ออัปเกรดเป็น Pro", 403)

    mode = "series" if data.get("mode") == "series" else "single"
    cfg_in = data.get("config") or {}
    duration = int(cfg_in.get("duration") or 0)
    if duration not in model["durations"]:
        return _bad(f"โมเดลนี้รองรับความยาว {', '.join(map(str, model['durations']))} วินาที")
    aspect = cfg_in.get("aspect_ratio") or ""
    if model["aspect_ratios"] and aspect not in model["aspect_ratios"]:
        return _bad("โมเดลนี้ไม่รองรับสัดส่วนภาพที่เลือก")
    resolution = cfg_in.get("resolution") or ""
    if model["resolutions"] and resolution and resolution not in model["resolutions"]:
        return _bad("โมเดลนี้ไม่รองรับความละเอียดที่เลือก")
    audio_mode = cfg_in.get("audio_mode") if cfg_in.get("audio_mode") in ("silent", "ambient", "voice") else "ambient"
    if not model["audio"] and not model["audio_unknown"]:
        audio_mode = "silent"

    scenes_in = [s for s in (data.get("scenes") or []) if (s.get("prompt") or "").strip()]
    if not scenes_in:
        return _bad("ยังไม่มี prompt — พิมพ์เองหรือกด \"ให้ AI ช่วยคิด Prompt\"")
    if mode == "single":
        scenes_in = scenes_in[:1]
    if len(scenes_in) > settings.VIDEO_MAX_SCENES:
        return _bad(f"สูงสุด {settings.VIDEO_MAX_SCENES} ฉาก")

    config = {
        "aspect_ratio": aspect, "resolution": resolution, "duration": duration,
        "audio_mode": audio_mode, "language": "en" if cfg_in.get("language") == "en" else "th",
        "video_type": str(cfg_in.get("video_type") or "")[:60], "style": str(cfg_in.get("style") or "")[:80],
        "seed": cfg_in.get("seed") if str(cfg_in.get("seed") or "").lstrip("-").isdigit() else None,
        "estimate": cfg_in.get("estimate"),
    }
    if mode == "series":
        config.update({
            "continuity": bool(cfg_in.get("continuity")) and "first_frame" in model["frames"],
            "music": bool(cfg_in.get("music")),
            "music_model": str(cfg_in.get("music_model") or "google/lyria-3-clip-preview")[:200],
            "music_volume": max(0.05, min(1.0, float(cfg_in.get("music_volume") or 0.25))),
        })

    title = (data.get("title") or "").strip() or (data.get("idea") or "").strip()[:60] or "วิดีโอใหม่"
    project = VideoProject.objects.create(
        user=user, mode=mode, title=title[:200], idea=(data.get("idea") or "")[:4000], model=model["id"],
        config=config, style_guide=(data.get("style_guide") or "")[:2000] if mode == "series" else "",
        music_prompt=(data.get("music_prompt") or "")[:2000] if mode == "series" else "",
        status=VideoProject.Status.QUEUED,
    )
    f = request.FILES.get("first_frame")
    if f and "first_frame" in model["frames"]:
        head = f.read(12)
        f.seek(0)
        ext = next((e for magic, e in IMAGE_MAGIC.items() if head.startswith(magic)), None)
        if ext and f.size <= settings.IMAGE_REF_MAX_BYTES:
            project.first_frame.save(f"first_frame.{ext}", ContentFile(f.read()), save=True)

    audio_capable = model["audio"] or model["audio_unknown"]
    for i, s in enumerate(scenes_in):
        scene = Scene(project=project, index=i, prompt=s["prompt"].strip()[:4000],
                      prompt_th=(s.get("prompt_th") or "").strip()[:6000],
                      narration=(s.get("narration") or "").strip()[:1000] if audio_mode == "voice" else "",
                      duration=duration)
        scene.final_prompt = compose_prompt(project, scene, audio_capable and audio_mode != "silent")
        scene.save()
    return JsonResponse({"ok": True, "id": project.pk, "url": reverse("videogen:project", args=[project.pk])})


def _project_json(p: VideoProject) -> dict:
    scenes = list(p.scenes.all())
    done = sum(1 for s in scenes if s.status == Scene.Status.COMPLETED)
    return {
        "id": p.pk, "title": p.title, "status": p.status, "status_label": p.get_status_display(),
        "is_active": p.is_active, "error": p.error, "cost_total": p.cost_total,
        "progress": round(done / len(scenes) * 100) if scenes else 0, "done": done, "total": len(scenes),
        "final_url": reverse("videogen:file", args=["final", p.pk]) if p.final_file else None,
        "music_url": reverse("videogen:file", args=["music", p.pk]) if p.music_file else None,
        "url": reverse("videogen:project", args=[p.pk]),
        "scenes": [{
            "id": s.pk, "index": s.index, "status": s.status, "status_label": s.get_status_display(),
            "error": s.error, "cost": s.cost, "source": s.source,
            "url": reverse("videogen:file", args=["scene", s.pk]) if s.file else None,
        } for s in scenes],
    }


@login_required
@require_GET
def api_status(request, pk):
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    if not p.is_active and not p.seen:
        p.seen = True
        p.save(update_fields=["seen"])
    return JsonResponse(_project_json(p))


@login_required
@require_GET
def api_badge(request):
    qs = VideoProject.objects.filter(user=request.user)
    finished = qs.filter(seen=False, status__in=["completed", "partial", "failed"]).order_by("-completed_at")[:5]
    return JsonResponse({
        "active": qs.filter(status__in=VideoProject.ACTIVE).count(),
        "unseen": [{"id": p.pk, "title": p.title, "status": p.status, "status_label": p.get_status_display(),
                    "url": reverse("videogen:project", args=[p.pk])} for p in finished],
    })


@login_required
@require_POST
def api_cancel(request, pk):
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    if p.is_active:
        p.scenes.exclude(status__in=[Scene.Status.COMPLETED, Scene.Status.FAILED]).update(status=Scene.Status.CANCELLED)
        p.status = VideoProject.Status.CANCELLED
        p.seen = True
        p.save()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def api_retry(request, pk):
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    if p.is_active:
        return _bad("งานนี้กำลังทำงานอยู่")
    n = p.scenes.filter(status__in=[Scene.Status.FAILED, Scene.Status.CANCELLED]).update(
        status=Scene.Status.PENDING, attempts=0, error="", job_id="", next_poll_at=None)
    if not n and p.status != VideoProject.Status.PARTIAL:
        return _bad("ไม่มีฉากที่ต้องลองใหม่")
    p.status, p.error, p.seen = VideoProject.Status.QUEUED, "", False
    p.save()
    return JsonResponse({"ok": True})


def _edit_sources(p: VideoProject) -> tuple[list[Scene], list[dict]]:
    """ฉากที่เสร็จแล้ว (ลำดับเดียวกับที่ worker ใช้รวมคลิป) + ข้อมูลคลิปสำหรับวางแผนตัดต่อ"""
    done = [s for s in p.scenes.all() if s.status == Scene.Status.COMPLETED and s.file]
    clips = []
    for s in done:
        info = media.probe(s.file.path)
        clips.append({"scene_id": s.pk, "duration": info["duration"] or float(s.duration),
                      "description": s.prompt, "narration": s.narration})
    return done, clips


@login_required
@require_POST
def api_edit_plan(request, pk):
    """ให้ AI วางแผนตัดต่อ (ยังไม่ render) — ผู้ใช้ดู/แก้แผนแล้วค่อยส่งไป api_edit_plan_apply"""
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    denied = _edit_plan_forbidden(request.user)
    if denied:
        return denied
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    if p.is_active:
        return _bad("งานนี้กำลังทำงานอยู่")
    api_key = request.user.profile.api_key
    if not api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key")
    try:
        done, clips = _edit_sources(p)
    except media.FFmpegMissing as e:
        return _bad(str(e), 500)
    if not clips:
        return _bad("ยังไม่มีฉากที่สร้างเสร็จให้ตัดต่อ")
    target = req.get("target_duration")
    try:
        target = float(target) if target not in (None, "") else None
    except (TypeError, ValueError):
        return _bad("target_duration ต้องเป็นตัวเลข")
    cfg = p.config or {}
    # ไม่จำกัดความยาวโจทย์: เพดานจริงคือ context ของโมเดลและ DATA_UPLOAD_MAX_MEMORY_SIZE
    brief, model = str(req.get("brief") or ""), _helper_model(request.user)
    selling_points = str(req.get("selling_points") or "").strip()  # หนึ่งบรรทัดต่อหนึ่งข้อ
    speech = None
    if req.get("speech"):  # {"method", "language"} — หน้าเว็บเรียก api_transcribe ครบทุกคลิปก่อนแล้ว
        try:
            transcripts = stt.cached(done, *stt.parse_options(req["speech"] if isinstance(req["speech"], dict) else {}))
        except stt.SttError as e:
            return _bad(str(e))
        if len(transcripts) < len(done):
            return _bad("ยังถอดเสียงไม่ครบทุกคลิป")
        for s, c in zip(done, clips):
            c["speech"] = stt.speech_text(transcripts[s.pk].units)
        if any(c["speech"] for c in clips):  # ไม่มีเสียงพูดเลย → ให้ AI เขียนซับตามโจทย์ตามปกติ
            def speech(plan):
                return stt.speech_subtitles(plan, done, transcripts)
    try:
        plan = editplan.plan_edit(
            api_key, model, clips, brief, target_duration=target,
            language=cfg.get("language", "th"), has_music=bool(p.music_file or (cfg.get("music") and p.music_prompt.strip())),
            selling_points=editplan.split_selling_points(selling_points),
            user_sounds={s.ref: s.name for s in request.user.sound_effects.all()}, speech_subtitles=speech)
    except editplan.PlanError as e:
        return JsonResponse({"error": "AI ร่างแผนที่ยังใช้ไม่ได้ — ลองกดวางแผนอีกครั้ง หรือเขียนโจทย์ให้ชัดขึ้น",
                             "problems": editplan.thai_problems(e.errors)}, status=502)
    except (ValueError, requests.RequestException) as e:
        return JsonResponse({"error": str(e)}, status=502)
    draft = EditPlan.objects.create(project=p, brief=brief, selling_points=selling_points, target_duration=target, model=model[:200],
                                    scene_ids=[c["scene_id"] for c in clips], ai_plan=plan)
    return JsonResponse({"ok": True, "plan_id": draft.pk, "plan": plan, "duration": round(editplan.timeline_duration(plan), 2),
                         "clips": [{k: c[k] for k in ("scene_id", "duration")} for c in clips]})


def _plan_blocked(problem: str, fix: str):
    """สั่งใช้แผนไม่ได้ด้วยเหตุที่ไม่ได้อยู่ในตัวแผน — รูปแบบเดียวกับปัญหาในแผนเพื่อให้หน้าเว็บแสดงเหมือนกัน"""
    return JsonResponse({"error": problem, "problems": [editplan._issue(None, None, None, problem, fix)]}, status=400)


def _same_plan(a: dict, b: dict, durations: list[float]) -> bool:
    """เทียบแผนหลัง normalize (ผู้ใช้ไม่ได้แก้อะไร = ค่าเท่ากันหลังเติมค่าเริ่มต้น)"""
    try:
        return editplan.validate_plan(a, durations) == b
    except editplan.PlanError:
        return False


@login_required
@require_POST
def api_edit_plan_apply(request, pk):
    """ตรวจแผน (ที่ AI ทำหรือผู้ใช้แก้) แล้วสั่ง worker รวมคลิปใหม่ตามแผน — {"clear": true} = กลับไปต่อคลิปแบบเดิม

    {"plan": {...}, "plan_id": n} — plan_id คือแผนในประวัติที่แผนนี้มาจาก (ร่างของ AI หรือแผนเก่าที่เปิดมาแก้ต่อ)
    ถ้าแก้ช่วงแล้วส่วนอื่นไม่พอดี (เช่น ซับอยู่หลังวิดีโอจบ) ตอบ 409 + needs_confirm พร้อมรายการที่จะปรับ
    และแผนที่ปรับแล้ว ส่งซ้ำพร้อม {"fit": true} = ผู้ใช้ยอมให้ปรับแล้ว
    {"check": true} = ตรวจอย่างเดียว ไม่บันทึก (หน้าเว็บเรียกระหว่างแก้แผน) ตอบ 200 พร้อม problems และ changes
    problems และ changes เป็นรายการของ editplan._issue
    ทุกครั้งที่สั่งใช้จะถูกบันทึกเป็น EditPlan สถานะ "ใช้อยู่" และแผนที่ใช้อยู่ก่อนหน้าเปลี่ยนเป็น "ถูกแทนที่"
    """
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    if p.is_active:
        return _plan_blocked("งานนี้กำลังทำงานอยู่", "รอให้งานเสร็จแล้วรีเฟรชหน้า จากนั้นเปิดแผนจากประวัติแผนตัดต่อ")
    cfg = dict(p.config or {})
    if req.get("clear"):
        cfg.pop("edit_plan", None)
        cfg.pop("edit_plan_scenes", None)
        cfg.pop("edit_plan_id", None)
        close_applied_plans(p, EditPlan.Status.CLEARED)
        if p.mode == VideoProject.Mode.SINGLE and p.final_file:
            p.final_file = ""  # คลิปเดี่ยวไม่มีไฟล์รวม — กลับไปแสดงคลิปเดิม (ผลตัดต่อเก่ายังอยู่ในประวัติ)
    else:
        denied = _edit_plan_forbidden(request.user)  # {"clear": true} ยังทำได้ทุกบัญชี
        if denied:
            return denied
        try:
            done, clips = _edit_sources(p)
        except media.FFmpegMissing as e:
            return _bad(str(e), 500)
        if not clips:
            return _plan_blocked("ยังไม่มีคลิปที่เสร็จแล้วให้ตัดต่อ", "รอให้ฉากสร้างเสร็จ หรืออัปโหลดคลิปก่อน")
        scene_ids = [s.pk for s in done]
        source = None
        if req.get("plan_id") not in (None, ""):
            pid = str(req.get("plan_id"))
            source = EditPlan.objects.filter(pk=int(pid), project=p).first() if pid.isdigit() else None
            if source is None:
                return _bad("ไม่พบแผนนี้ในประวัติของงาน", 404)
            if list(source.scene_ids or []) != scene_ids:
                return _plan_blocked("คลิปเปลี่ยนไปหลังจากวางแผนนี้ (ลำดับ เพิ่ม หรือลบคลิป)",
                                     "รีเฟรชหน้าแล้วให้ AI วางแผนใหม่ หรือจัดคลิปกลับเป็นเหมือนเดิม")
        durations, fitted = [c["duration"] for c in clips], req.get("plan")
        plan, changes, problems = None, [], []
        try:
            fitted, changes = editplan.fit_plan(fitted, durations)
            plan = editplan.validate_plan(fitted, durations)
        except editplan.PlanError as e:
            problems = editplan.thai_problems(e.errors, fitted)
        else:
            problems = editplan.sound_problems(fitted, sfx.sound_paths(plan, request.user.pk)[1])
        if req.get("check"):
            return JsonResponse({"ok": True, "problems": problems, "changes": changes, "plan": plan})
        if problems:
            return JsonResponse({"error": "แผนตัดต่อนี้ยังใช้ไม่ได้", "problems": problems}, status=400)
        if changes and not req.get("fit"):
            return JsonResponse({"error": "บางส่วนของแผนไม่พอดีกับวิดีโอหลังแก้", "needs_confirm": True,
                                 "changes": changes, "plan": plan}, status=409)
        cfg["edit_plan"], cfg["edit_plan_scenes"] = plan, scene_ids
        close_applied_plans(p, EditPlan.Status.REPLACED)
        now = timezone.now()
        if source is not None and source.status == EditPlan.Status.DRAFT:
            record = source  # ร่างของ AI ที่ยังไม่เคยใช้ → บันทึกฉบับที่สั่งใช้ลงแถวเดิม
        else:  # แผนเก่าที่เปิดมาใช้ซ้ำ/แก้ต่อ หรือแผนที่เขียนเองผ่าน API → แถวใหม่ (เก็บร่างของ AI ต้นทางไว้ด้วย)
            record = EditPlan(project=p, scene_ids=scene_ids, brief=source.brief if source else "",
                              selling_points=source.selling_points if source else "",
                              target_duration=source.target_duration if source else None,
                              model=source.model if source else "", ai_plan=source.ai_plan if source else None)
        record.status, record.final_plan, record.applied_at, record.closed_at = EditPlan.Status.APPLIED, plan, now, None
        record.edited = record.ai_plan is None or not _same_plan(record.ai_plan, plan, durations)
        record.save()
        cfg["edit_plan_id"] = record.pk
    p.config = cfg
    p.status, p.error, p.seen = VideoProject.Status.RUNNING, "", False  # worker เห็นว่าทุกฉากเสร็จ → _finalize ใหม่
    p.save()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def api_delete(request, pk):
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    p.delete()
    return JsonResponse({"ok": True, "url": reverse("videogen:index")})


@login_required
@require_POST
def api_rename(request, pk):
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    try:
        title = (json.loads(request.body or b"{}").get("title") or "").strip()
    except json.JSONDecodeError:
        title = ""
    if not title:
        return _bad("ชื่อว่าง")
    p.title = title[:200]
    p.save(update_fields=["title"])
    return JsonResponse({"ok": True, "title": p.title})


# ---------------------------------------------------------------------------
# ดาวน์โหลดทั้งหมดเป็น ZIP (วิดีโอรวม + ทุกฉาก + เพลง + prompt)
# ---------------------------------------------------------------------------
@login_required
@require_GET
def download_zip(request, pk):
    p = get_object_or_404(VideoProject, pk=pk, user=request.user)
    scenes = list(p.scenes.all())
    base = _slug(p.title)
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    lines = [f"{p.title}", f"โมเดล: {p.model}", f"การตั้งค่า: {json.dumps(p.config, ensure_ascii=False)}", ""]
    if p.style_guide:
        lines += ["Style guide:", p.style_guide, ""]
    with zipfile.ZipFile(tmp.name, "w", compression=zipfile.ZIP_STORED) as z:  # mp4 บีบอัดอยู่แล้ว
        if p.final_file and os.path.exists(p.final_file.path):
            z.write(p.final_file.path, f"{base}-full.mp4")
        for s in scenes:
            if s.is_upload:
                lines += [f"คลิป {s.index + 1} ({s.duration}s) — อัปโหลดเอง: {s.original_name}", ""]
            else:
                lines += [f"ฉาก {s.index + 1} (v{s.version}, {s.duration}s) — {s.get_status_display()}", s.prompt]
                if s.narration:
                    lines.append(f"บทพูด: {s.narration}")
                lines.append("")
            if s.file and os.path.exists(s.file.path):
                ext = os.path.splitext(s.file.name)[1] or ".mp4"
                z.write(s.file.path, f"scenes/scene{s.index + 1:02d}{ext}")
        if p.music_file and os.path.exists(p.music_file.path):
            z.write(p.music_file.path, "music" + os.path.splitext(p.music_file.name)[1])
        if p.music_prompt:
            lines += ["Prompt เพลง:", p.music_prompt]
        z.writestr("prompts.txt", "\n".join(lines))

    class _CleanupFile(FileResponse):
        def close(self):
            super().close()
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    return _CleanupFile(open(tmp.name, "rb"), as_attachment=True, filename=f"{base}.zip", content_type="application/zip")


# ---------------------------------------------------------------------------
# แก้ไขทีละฉาก
# ---------------------------------------------------------------------------
@login_required
@require_POST
def api_assist_scene(request):
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    api_key = request.user.profile.api_key
    if not api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key")
    scene_id = req.get("scene_id")
    if scene_id:  # จากหน้าผลงาน → ใช้บริบทจากโปรเจกต์จริง
        s = get_object_or_404(Scene, pk=scene_id, project__user=request.user)
        if s.is_upload:
            return _bad("คลิปที่อัปโหลดเองแก้ prompt ไม่ได้")
        p = s.project
        scenes = list(p.scenes.all())
        cfg = p.config or {}
        req.update({
            "idea": p.idea, "style_guide": p.style_guide, "video_type": cfg.get("video_type"), "style": cfg.get("style"),
            "audio_mode": cfg.get("audio_mode"), "language": cfg.get("language", "th"), "duration": s.duration,
            "index": s.index, "total": len(scenes),
            "prev_prompt": scenes[s.index - 1].prompt if s.index > 0 else "",
            "next_prompt": scenes[s.index + 1].prompt if s.index + 1 < len(scenes) else "",
        })
    try:
        result = client.assist_scene(api_key, _helper_model(request.user), req)
    except (ValueError, requests.RequestException) as e:
        return JsonResponse({"error": str(e)}, status=502)
    return JsonResponse({"ok": True, **result})


@login_required
@require_POST
def api_scene_regenerate(request, pk):
    s = get_object_or_404(Scene, pk=pk, project__user=request.user)
    p = s.project
    if s.is_upload or p.is_upload_only:
        return _bad("คลิปที่อัปโหลดเองสร้างใหม่ด้วย AI ไม่ได้")
    if p.is_active:
        return _bad("งานนี้กำลังทำงานอยู่ — รอให้เสร็จก่อนแล้วค่อยแก้ไขฉาก")
    if not request.user.profile.has_api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key")
    try:
        body = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return _bad("prompt ว่าง")
    model = client.find_video_model(p.model)
    audio_mode = (p.config or {}).get("audio_mode", "ambient")
    audio_capable = bool(model and (model["audio"] or model["audio_unknown"])) and audio_mode != "silent"

    if s.file or s.job_id:  # เก็บเวอร์ชันเดิมไว้ในประวัติ
        SceneVersion.objects.create(scene=s, version=s.version, prompt=s.prompt, prompt_th=s.prompt_th, narration=s.narration,
                                    final_prompt=s.final_prompt, file=s.file.name if s.file else "", cost=s.cost,
                                    created_at=s.completed_at or s.submitted_at or p.created_at)
        s.version += 1
    s.prompt_th = (body.get("prompt_th") or "").strip()[:6000] if prompt != s.prompt else s.prompt_th
    s.prompt = prompt[:4000]
    s.narration = (body.get("narration") or "").strip()[:1000] if audio_mode == "voice" else ""
    s.final_prompt = compose_prompt(p, s, audio_capable)
    s.file = None  # ไฟล์เดิมย้ายไปอยู่ในประวัติแล้ว (ไม่ลบ)
    s.status, s.job_id, s.attempts, s.error, s.cost = Scene.Status.PENDING, "", 0, "", None
    s.next_poll_at = s.submitted_at = s.completed_at = None
    s.save()
    p.status, p.error, p.seen, p.completed_at = VideoProject.Status.QUEUED, "", False, None
    p.save()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def api_scene_restore(request, pk):
    v = get_object_or_404(SceneVersion, pk=pk, scene__project__user=request.user)
    s, p = v.scene, v.scene.project
    if p.is_active:
        return _bad("งานนี้กำลังทำงานอยู่ — รอให้เสร็จก่อน")
    if not v.file:
        return _bad("เวอร์ชันนี้ไม่มีไฟล์วิดีโอ")
    # สลับ: เวอร์ชันปัจจุบันกลายเป็นประวัติ เวอร์ชันที่เลือกกลับมาเป็นปัจจุบัน
    cur = {"version": s.version, "prompt": s.prompt, "prompt_th": s.prompt_th, "narration": s.narration, "final_prompt": s.final_prompt,
           "file": s.file.name if s.file else "", "cost": s.cost, "created_at": s.completed_at or p.created_at}
    s.version, s.prompt, s.prompt_th, s.narration, s.final_prompt, s.file, s.cost = (
        v.version, v.prompt, v.prompt_th, v.narration, v.final_prompt, v.file.name, v.cost)
    s.status, s.error, s.completed_at = Scene.Status.COMPLETED, "", v.created_at
    s.save()
    if cur["file"] or cur["prompt"]:
        SceneVersion.objects.filter(pk=v.pk).update(**cur)
    else:
        SceneVersion.objects.filter(pk=v.pk).delete()
    if p.mode == VideoProject.Mode.SERIES:
        p.status = VideoProject.Status.RUNNING  # worker จะรวมคลิปใหม่ให้
    p.seen = False
    p.save()
    return JsonResponse({"ok": True})


def _latest_captions(project) -> dict:
    """คำอธิบายล่าสุดของแต่ละภาษา {"th": {...}, "en": {...}} สำหรับเปิดหน้าต่างครั้งแรก"""
    out = {}
    for c in project.captions.all()[:60]:
        out.setdefault(c.lang, c.as_dict())
    return out


@login_required
@require_POST
def api_assist_description(request):
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    api_key = request.user.profile.api_key
    if not api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key")
    if req.get("action") not in ("expand", "ideas", "caption"):
        return _bad("action ไม่ถูกต้อง")
    project = None
    if req.get("project_id"):  # คำอธิบายสำหรับโพสต์จากหน้าผลงาน
        project = get_object_or_404(VideoProject, pk=req["project_id"], user=request.user)
        scenes = list(project.scenes.all())
        cfg = project.config or {}
        req.update({
            "mode": project.mode, "title": project.title, "idea": project.idea, "video_type": cfg.get("video_type"),
            "style": cfg.get("style"), "aspect_ratio": cfg.get("aspect_ratio"), "seconds": sum(x.duration for x in scenes),
            "scenes": [(x.narration + " — " if x.narration else "") + x.prompt[:300] for x in scenes],
        })
    try:
        result = client.assist_description(api_key, _helper_model(request.user), req)
    except (ValueError, requests.RequestException) as e:
        return JsonResponse({"error": str(e)}, status=502)
    if req["action"] == "caption":  # เก็บประวัติทุกครั้งที่ AI เขียน
        cap = PostCaption.objects.create(
            user=request.user, project=project, lang=result["lang"], source=PostCaption.Source.AI,
            title=result["title"][:200], description=result["description"], hashtags=result["hashtags"],
            idea=(project.idea if project else str(req.get("idea") or ""))[:2000])
        result = cap.as_dict()
    return JsonResponse({"ok": True, **result})


def _caption_qs(request, project_id):
    qs = PostCaption.objects.filter(user=request.user)
    if project_id:
        project = get_object_or_404(VideoProject, pk=project_id, user=request.user)
        return qs.filter(project=project), project
    return qs.filter(project__isnull=True), None


@login_required
@require_GET
def api_captions(request):
    """ประวัติคำอธิบายสำหรับโพสต์ — ของงานวิดีโอ (?project=<id>) หรือของหน้าสร้าง (ไม่ระบุ)"""
    qs, _ = _caption_qs(request, request.GET.get("project"))
    return JsonResponse({"ok": True, "items": [c.as_dict() for c in qs[:100]]})


@login_required
@require_POST
def api_caption_save(request):
    """บันทึกข้อความที่ผู้ใช้แก้เองเป็นอีกเวอร์ชันในประวัติ"""
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    _, project = _caption_qs(request, req.get("project_id"))
    title, desc = str(req.get("title") or "").strip(), str(req.get("description") or "").strip()
    if not (title or desc):
        return _bad("ยังไม่มีข้อความให้บันทึก")
    tags = req.get("hashtags") or []
    if isinstance(tags, str):
        tags = tags.split()
    lang = req.get("lang") if req.get("lang") in PostCaption.Lang.values else "th"
    cap = PostCaption.objects.create(
        user=request.user, project=project, lang=lang, source=PostCaption.Source.EDITED, title=title[:200],
        description=desc, hashtags=[str(t) for t in tags if str(t).strip()][:30],
        idea=(project.idea if project else str(req.get("idea") or ""))[:2000])
    return JsonResponse({"ok": True, **cap.as_dict()})


@login_required
@require_POST
def api_caption_delete(request, pk):
    cap = get_object_or_404(PostCaption, pk=pk, user=request.user)
    cap.delete()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def api_translate(request):
    """แปล prompt เป็นภาษาไทย — ถ้าระบุ scene_ids จะบันทึกคำแปลไว้ (ครั้งต่อไปไม่ต้องแปลซ้ำ)"""
    try:
        req = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _bad("invalid json")
    texts = [str(t) for t in (req.get("texts") or []) if str(t).strip()][:30]
    if not texts:
        return _bad("ไม่มีข้อความ")
    api_key = request.user.profile.api_key
    if not api_key:
        return _bad("ยังไม่ได้ตั้งค่า OpenRouter API Key")
    model = _helper_model(request.user)
    try:
        out = client.translate_th(api_key, model, texts)
    except (ValueError, requests.RequestException) as e:
        logger.warning("translate_th failed (model=%s): %s", model, e)
        return JsonResponse({"error": f"{e} (โมเดล: {model})"}, status=502)
    except Exception as e:  # noqa: BLE001 — ส่งข้อความกลับไปให้หน้าเว็บแสดงแทน error 500
        logger.exception("translate_th crashed (model=%s)", model)
        return JsonResponse({"error": f"{type(e).__name__}: {e} (โมเดล: {model})"}, status=500)
    for sid, text, th in zip(req.get("scene_ids") or [], texts, out):
        if sid:
            Scene.objects.filter(pk=sid, project__user=request.user, prompt=text).update(prompt_th=th)
    for vid, text, th in zip(req.get("version_ids") or [], texts, out):
        if vid:
            SceneVersion.objects.filter(pk=vid, scene__project__user=request.user, prompt=text).update(prompt_th=th)
    return JsonResponse({"ok": True, "translations": out})
