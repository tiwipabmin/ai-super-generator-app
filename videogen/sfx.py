"""เสียงเอฟเฟกต์ของการตัดต่อด้วย AI — เสียงที่มากับแอป + เสียงที่ผู้ใช้อัปโหลด (ใช้ได้ทุกงานของผู้ใช้คนนั้น)"""
import os
import tempfile
import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.files import File
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import media
from .editplan import SFX_BUILTIN, sound_events
from .models import SoundEffect

BUILTIN_DIR = settings.BASE_DIR / "static" / "sfx"


def _bad(msg, status=400):
    return JsonResponse({"error": msg}, status=status)


def _as_dict(s: SoundEffect) -> dict:
    return {"ref": s.ref, "label": s.name, "url": reverse("videogen:file", args=["sfx", s.pk]),
            "delete_url": reverse("videogen:api_sfx_delete", args=[s.pk])}


def sound_list(user) -> list[dict]:
    """เสียงที่เลือกได้ในหน้าแก้แผน"""
    builtin = [{"ref": k, "label": label, "url": static(f"sfx/{k}.wav")} for k, label in SFX_BUILTIN.items()]
    return builtin + [_as_dict(s) for s in user.sound_effects.all()]


def sound_paths(plan: dict, user_id: int) -> tuple[dict[str, str], set[str]]:
    """({เสียงในแผน: path}, เสียงที่ไม่มีแล้วหรือไม่ใช่ของผู้ใช้คนนี้)"""
    refs = {ref for _, ref in sound_events(plan)}
    paths = {r: str(BUILTIN_DIR / f"{r}.wav") for r in refs if r in SFX_BUILTIN}
    ids = [int(r.split(":")[1]) for r in refs if r not in paths]
    for s in SoundEffect.objects.filter(pk__in=ids, user_id=user_id):
        if s.file and os.path.exists(s.file.path):
            paths[s.ref] = s.file.path
    return paths, refs - paths.keys()


@login_required
@require_POST
def api_upload(request):
    if not request.user.can_use_paid_models:
        return _bad("อัปโหลดเสียงเอฟเฟกต์ได้เฉพาะบัญชี Pro / Admin", 403)
    f = request.FILES.get("file")
    if not f or not f.size:
        return _bad("เลือกไฟล์เสียงก่อน")
    base, ext = os.path.splitext((f.name or "").replace("\\", "/").split("/")[-1])
    if ext.lower() not in settings.SFX_UPLOAD_EXTS:
        return _bad("รองรับเฉพาะ " + ", ".join(e.lstrip(".").upper() for e in settings.SFX_UPLOAD_EXTS))
    if f.size > settings.SFX_UPLOAD_MAX_MB * 1024 * 1024:
        return _bad(f"ไฟล์เสียงต้องไม่เกิน {settings.SFX_UPLOAD_MAX_MB} MB")
    if request.user.sound_effects.count() >= settings.SFX_MAX_PER_USER:
        return _bad(f"เก็บเสียงได้ไม่เกิน {settings.SFX_MAX_PER_USER} เสียง — ลบเสียงที่ไม่ใช้ก่อน")
    with tempfile.TemporaryDirectory() as tmp:
        src, out = os.path.join(tmp, "in" + ext.lower()), os.path.join(tmp, "out.wav")
        with open(src, "wb") as fh:
            for chunk in f.chunks():
                fh.write(chunk)
        try:
            info = media.probe(src)
            if not info["has_audio"] or not info["duration"]:
                return _bad("เปิดไฟล์เสียงนี้ไม่ได้")
            if info["duration"] > settings.SFX_MAX_SECONDS + 0.1:
                return _bad(f"เสียงต้องยาวไม่เกิน {settings.SFX_MAX_SECONDS} วินาที")
            # แปลงเป็น WAV เสมอ → เล่นได้ทุกเบราว์เซอร์ และไม่เก็บไฟล์ต้นฉบับที่อาจมีข้อมูลอื่นแฝง
            p = media._run(["-y", "-i", src, "-vn", "-map_metadata", "-1", "-ac", "2", "-ar", "48000", "-c:a", "pcm_s16le", out], timeout=60)
        except media.FFmpegMissing as e:
            return _bad(str(e), 500)
        if p.returncode != 0:
            return _bad("แปลงไฟล์เสียงนี้ไม่สำเร็จ")
        sound = SoundEffect(user=request.user, name=base.strip()[:80] or "เสียง")
        with open(out, "rb") as fh:
            sound.file.save(f"{uuid.uuid4().hex[:12]}.wav", File(fh), save=True)
    return JsonResponse({"ok": True, "sound": _as_dict(sound)})


@login_required
@require_POST
def api_delete(request, pk):
    get_object_or_404(SoundEffect, pk=pk, user=request.user).delete()  # signal ลบไฟล์ให้
    return JsonResponse({"ok": True})
