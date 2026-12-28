"""คลิปจากภายนอก — อัปโหลดวิดีโอเข้างาน, จัดลำดับคลิป, ลบคลิป และสั่งรวมเป็นวิดีโอเดียว

คลิปที่อัปโหลดถูกเก็บเป็น Scene (source="upload", status=completed) ในงานเดียวกับฉากที่ AI สร้าง
ลำดับ (Scene.index) จึงใช้ร่วมกัน และตอนรวม worker ใช้ media.stitch ตัวเดิมรวมทั้งสองแบบเข้าด้วยกัน
"""
import json
import logging
import os
import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F, Max
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import media
from .models import UPLOAD_MODEL, EditPlan, Scene, VideoProject, close_applied_plans

log = logging.getLogger(__name__)


class UploadError(ValueError):
    pass


def _bad(msg, status=400):
    return JsonResponse({"error": msg}, status=status)


def _clean_name(name: str) -> str:
    return (name or "").replace("\\", "/").split("/")[-1].strip()[:255] or "clip"


def _validate_files(project: VideoProject | None, files) -> None:
    exts = settings.VIDEO_UPLOAD_EXTS
    if not files:
        raise UploadError("เลือกไฟล์วิดีโออย่างน้อย 1 ไฟล์")
    if len(files) > settings.VIDEO_UPLOAD_MAX_FILES:
        raise UploadError(f"อัปโหลดได้ครั้งละไม่เกิน {settings.VIDEO_UPLOAD_MAX_FILES} ไฟล์")
    bad = [f.name for f in files if os.path.splitext(f.name or "")[1].lower() not in exts]
    if bad:
        raise UploadError(f"รองรับเฉพาะ {', '.join(e.lstrip('.').upper() for e in exts)} — ไฟล์ที่ไม่รองรับ: {_clean_name(bad[0])}")
    if any(not f.size for f in files):
        raise UploadError("มีไฟล์ว่าง (0 ไบต์)")
    if sum(f.size for f in files) > settings.VIDEO_UPLOAD_MAX_MB * 1024 * 1024:
        raise UploadError(f"ขนาดรวมเกิน {settings.VIDEO_UPLOAD_MAX_MB} MB ต่อครั้ง — แบ่งอัปโหลดหลายรอบ")
    existing = project.scenes.count() if project else 0
    if existing + len(files) > settings.VIDEO_MAX_CLIPS:
        raise UploadError(f"งานหนึ่งมีคลิปได้ไม่เกิน {settings.VIDEO_MAX_CLIPS} คลิป (ตอนนี้มี {existing})")


def save_uploads(project: VideoProject, files) -> list[Scene]:
    """บันทึกไฟล์เป็น Scene ต่อท้ายงาน — ถ้าไฟล์ใดเปิดไม่ได้จะยกเลิกทั้งชุด (ลบไฟล์ที่บันทึกไปแล้ว)"""
    _validate_files(project, files)
    start = (project.scenes.aggregate(m=Max("index"))["m"] + 1) if project.scenes.exists() else 0
    created: list[Scene] = []
    scene = None
    try:
        for i, f in enumerate(files):
            name = _clean_name(f.name)
            ext = os.path.splitext(name)[1].lower()
            scene = Scene(project=project, index=start + i, source=Scene.Source.UPLOAD, original_name=name,
                          prompt=name, status=Scene.Status.COMPLETED, completed_at=timezone.now())
            scene.file.save(f"clip_{uuid.uuid4().hex[:12]}{ext}", f, save=False)
            info = media.video_info(scene.file.path)
            if not info:
                raise UploadError(f"เปิดไฟล์ {name} ไม่ได้ — ตรวจว่าเป็นวิดีโอที่เล่นได้")
            scene.duration = max(1, round(info["duration"] or 1))
            scene.save()
            created.append(scene)
            scene = None
    except media.FFmpegMissing as e:
        _rollback(created, scene)
        raise UploadError(str(e)) from e
    except Exception:
        _rollback(created, scene)
        raise
    return created


def _rollback(created: list[Scene], unsaved: Scene | None) -> None:
    if unsaved is not None and unsaved.file:
        unsaved.file.delete(save=False)
    for s in created:
        s.delete()  # signal ลบไฟล์ให้


def _mark_final_stale(project: VideoProject) -> None:
    """ลำดับ/รายการคลิปเปลี่ยน → วิดีโอรวมเดิมไม่ตรงแล้ว (เก็บไฟล์ไว้จนกว่าจะรวมใหม่)"""
    if project.final_file:
        cfg = dict(project.config or {})
        cfg["final_stale"] = True
        project.config = cfg
        project.save(update_fields=["config", "updated_at"])


def _reindex(project: VideoProject, ordered_ids: list[int]) -> None:
    with transaction.atomic():
        # ย้ายออกไปก่อนเพื่อไม่ชน unique (project, index)
        project.scenes.update(index=F("index") + 100000)
        for i, sid in enumerate(ordered_ids):
            Scene.objects.filter(pk=sid, project=project).update(index=i)


def _project_or_error(request, pk):
    project = get_object_or_404(VideoProject, pk=pk, user=request.user)
    if project.is_active:
        return project, _bad("งานนี้กำลังทำงานอยู่ — รอให้เสร็จก่อน")
    return project, None


def _start_merge(project: VideoProject) -> None:
    """ให้ worker รวมคลิปใหม่ (ใช้ _finalize → media.stitch ตัวเดิม)"""
    project.status, project.error, project.seen, project.completed_at = VideoProject.Status.RUNNING, "", False, None
    project.save()


# ---------------------------------------------------------------------------
# Pages / API
# ---------------------------------------------------------------------------
@login_required
def upload_page(request):
    from .views import _sidebar

    return render(request, "videogen/upload.html", {
        "projects": _sidebar(request.user),
        "max_files": settings.VIDEO_UPLOAD_MAX_FILES,
        "max_mb": settings.VIDEO_UPLOAD_MAX_MB,
        "exts": ",".join(settings.VIDEO_UPLOAD_EXTS),
        "ext_label": ", ".join(e.lstrip(".").upper() for e in settings.VIDEO_UPLOAD_EXTS),
    })


@login_required
@require_POST
def api_upload_create(request):
    """สร้างงานใหม่จากคลิปที่อัปโหลดล้วน ๆ (ไม่ใช้ AI) แล้วรวมให้อัตโนมัติถ้ามีมากกว่า 1 คลิป"""
    files = request.FILES.getlist("files")
    title = (request.POST.get("title") or "").strip() or (_clean_name(files[0].name) if files else "") or "วิดีโออัปโหลด"
    project = VideoProject.objects.create(
        user=request.user, mode=VideoProject.Mode.SERIES, title=title[:200], model=UPLOAD_MODEL,
        config={"audio_mode": "ambient", "uploaded": True}, status=VideoProject.Status.COMPLETED, seen=True,
        completed_at=timezone.now(),
    )
    try:
        clips = save_uploads(project, files)
    except UploadError as e:
        project.delete()
        return _bad(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("upload failed")
        project.delete()
        return _bad(f"อัปโหลดไม่สำเร็จ: {e}", 500)
    if len(clips) > 1 and request.POST.get("merge", "1") == "1":
        _start_merge(project)
    return JsonResponse({"ok": True, "id": project.pk, "url": reverse("videogen:project", args=[project.pk]),
                         "count": len(clips)})


@login_required
@require_POST
def api_clips_upload(request, pk):
    """เพิ่มคลิปจากภายนอกเข้างานที่มีอยู่ (ต่อท้ายฉากที่ AI สร้าง)"""
    project, err = _project_or_error(request, pk)
    if err:
        return err
    try:
        clips = save_uploads(project, request.FILES.getlist("files"))
    except UploadError as e:
        return _bad(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("upload failed")
        return _bad(f"อัปโหลดไม่สำเร็จ: {e}", 500)
    _mark_final_stale(project)
    return JsonResponse({"ok": True, "count": len(clips), "ids": [c.pk for c in clips]})


@login_required
@require_POST
def api_clips_order(request, pk):
    project, err = _project_or_error(request, pk)
    if err:
        return err
    try:
        order = json.loads(request.body or b"{}").get("order")
    except json.JSONDecodeError:
        return _bad("invalid json")
    ids = list(project.scenes.values_list("pk", flat=True))
    if (not isinstance(order, list) or len(order) != len(ids) or not all(isinstance(i, int) for i in order)
            or set(order) != set(ids)):
        return _bad("รายการคลิปเปลี่ยนไปแล้ว — รีเฟรชหน้าแล้วลองใหม่")
    if order != ids:  # ids เรียงตาม index อยู่แล้ว
        _reindex(project, order)
        _mark_final_stale(project)
    return JsonResponse({"ok": True})


@login_required
@require_POST
def api_clip_delete(request, pk):
    scene = get_object_or_404(Scene, pk=pk, project__user=request.user)
    project = scene.project
    if project.is_active:
        return _bad("งานนี้กำลังทำงานอยู่ — รอให้เสร็จก่อน")
    if not scene.is_upload:
        return _bad("ลบได้เฉพาะคลิปที่อัปโหลดเอง")
    scene.delete()
    _reindex(project, list(project.scenes.values_list("pk", flat=True)))
    _mark_final_stale(project)
    return JsonResponse({"ok": True})


def _plan_mismatch(project: VideoProject) -> dict | None:
    """แผน Auto-edit ที่เก็บไว้ไม่ตรงกับคลิปปัจจุบัน (ลำดับเปลี่ยน/เพิ่ม/ลบคลิป) → ข้อมูลสำหรับถามผู้ใช้, ตรงกัน/ไม่มีแผน → None"""
    cfg = project.config or {}
    if not cfg.get("edit_plan"):
        return None
    done = list(project.scenes.filter(status=Scene.Status.COMPLETED).exclude(file="").values_list("pk", flat=True))
    planned = list(cfg.get("edit_plan_scenes") or [])
    if planned == done:
        return None
    missing = [i for i in planned if i not in done]
    return {
        "can_keep": bool(planned) and not missing,  # ใช้แผนเดิมได้เมื่อคลิปในแผนยังอยู่ครบ (คลิปใหม่จะไม่อยู่ในวิดีโอ)
        "missing": len(missing),
        "added": len([i for i in done if i not in planned]),
        "reordered": not missing and [i for i in done if i in planned] != planned,
    }


@login_required
@require_POST
def api_merge(request, pk):
    """รวมคลิปทั้งหมดตามลำดับปัจจุบัน (ฉากที่ AI สร้าง + คลิปที่อัปโหลด)

    ถ้ามีแผน Auto-edit ที่ไม่ตรงกับคลิปแล้ว ต้องส่ง {"edit_plan": "keep"|"drop"} มาด้วย
    ไม่งั้นตอบ 409 + needs_confirm ให้หน้าเว็บถามผู้ใช้ก่อน (ไม่ทิ้งแผนเงียบ ๆ)
    """
    project, err = _project_or_error(request, pk)
    if err:
        return err
    try:
        choice = (json.loads(request.body or b"{}") or {}).get("edit_plan")
    except (json.JSONDecodeError, AttributeError):
        choice = None
    ready = project.scenes.filter(status=Scene.Status.COMPLETED).exclude(file="").count()
    if ready < 2:
        return _bad("ต้องมีคลิปที่พร้อมอย่างน้อย 2 คลิปจึงจะรวมได้")
    mismatch = _plan_mismatch(project)
    if mismatch:
        if choice == "drop":
            cfg = dict(project.config or {})
            cfg.pop("edit_plan", None)
            cfg.pop("edit_plan_scenes", None)
            cfg.pop("edit_plan_id", None)
            project.config = cfg
            close_applied_plans(project, EditPlan.Status.CLEARED)
        elif not (choice == "keep" and mismatch["can_keep"]):
            return JsonResponse({"error": "แผนตัดต่อ AI ไม่ตรงกับคลิปปัจจุบันแล้ว — เลือกก่อนว่าจะใช้แผนเดิมหรือไม่",
                                 "needs_confirm": True, **mismatch}, status=409)
    _start_merge(project)
    return JsonResponse({"ok": True})
