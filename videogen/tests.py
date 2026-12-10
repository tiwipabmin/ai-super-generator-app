"""ทดสอบการอัปโหลดคลิปจากภายนอก / จัดลำดับ / รวมกับฉากที่ AI สร้าง (ใช้ ffmpeg จริงกับคลิปสั้น ๆ)"""
import json
import os
import shutil
import tempfile

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User

from . import media, worker
from .models import UPLOAD_MODEL, Scene, VideoProject

_MEDIA = tempfile.mkdtemp(prefix="vg-test-media-")
_CLIPS: dict[str, bytes] = {}


def make_clip(ext=".mp4", size="320x240", seconds=1, color="red", audio=True) -> bytes:
    key = f"{ext}{size}{seconds}{color}{audio}"
    if key not in _CLIPS:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "c" + ext)
            args = ["-y", "-f", "lavfi", "-i", f"color=c={color}:s={size}:d={seconds}:r=24"]
            if audio:
                args += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
            if ext == ".webm":
                args += ["-c:v", "libvpx-vp9", "-b:v", "200k"] + (["-c:a", "libopus"] if audio else [])
            else:
                args += ["-c:v", "libx264", "-pix_fmt", "yuv420p"] + (["-c:a", "aac"] if audio else [])
            p = media._run(args + ["-shortest", out], timeout=120)
            assert p.returncode == 0, p.stderr.decode()[-500:]
            with open(out, "rb") as fh:
                _CLIPS[key] = fh.read()
    return _CLIPS[key]


def upload(name, data, ctype="video/mp4"):
    return SimpleUploadedFile(name, data, content_type=ctype)


@override_settings(MEDIA_ROOT=_MEDIA, VIDEO_WORKER_AUTOSTART=False)
class ClipUploadTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(os.path.join(_MEDIA, "videogen"), ignore_errors=True)  # id ซ้ำได้ข้ามเทสต์
        self.user = User.objects.create_user("u1", password="pw")
        self.client.force_login(self.user)

    def _generated_project(self, n=1, mode=VideoProject.Mode.SINGLE):
        p = VideoProject.objects.create(user=self.user, mode=mode, title="gen", model="some/model",
                                        config={"duration": 1}, status=VideoProject.Status.COMPLETED)
        for i in range(n):
            s = Scene(project=p, index=i, prompt=f"scene {i}", duration=1, status=Scene.Status.COMPLETED)
            s.file.save(f"scene_{i + 1:02d}.mp4", ContentFile(make_clip(color="blue")), save=False)
            s.save()
        return p

    # ---------- upload into an existing generated project ----------
    def test_upload_appends_clips_after_generated_scenes(self):
        p = self._generated_project(1)
        r = self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {
            "files": [upload("a.mp4", make_clip()), upload("b.mov", make_clip(), "video/quicktime")]})
        self.assertEqual(r.status_code, 200, r.content)
        scenes = list(p.scenes.all())
        self.assertEqual([s.index for s in scenes], [0, 1, 2])
        self.assertEqual([s.source for s in scenes], ["generated", "upload", "upload"])
        self.assertEqual(scenes[1].original_name, "a.mp4")
        self.assertEqual(scenes[2].status, Scene.Status.COMPLETED)
        self.assertGreaterEqual(scenes[2].duration, 1)

    def test_upload_rejects_unsupported_extension(self):
        p = self._generated_project(1)
        r = self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {"files": [upload("x.avi", b"abc")]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(p.scenes.count(), 1)

    def test_upload_rolls_back_when_a_file_is_not_a_video(self):
        p = self._generated_project(1)
        r = self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {
            "files": [upload("ok.mp4", make_clip()), upload("bad.mp4", b"not a video at all")]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(p.scenes.count(), 1)
        folder = os.path.join(_MEDIA, "videogen", str(self.user.pk), str(p.pk))
        clip_files = [f for f in os.listdir(folder) if f.startswith("clip_")]
        self.assertEqual(clip_files, [])

    @override_settings(VIDEO_UPLOAD_MAX_FILES=2)
    def test_upload_limits_file_count(self):
        p = self._generated_project(1)
        r = self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {
            "files": [upload(f"{i}.mp4", make_clip()) for i in range(3)]})
        self.assertEqual(r.status_code, 400)

    def test_upload_blocked_while_project_active(self):
        p = self._generated_project(1)
        p.status = VideoProject.Status.RUNNING
        p.save()
        r = self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {"files": [upload("a.mp4", make_clip())]})
        self.assertEqual(r.status_code, 400)

    def test_other_users_project_is_404(self):
        other = User.objects.create_user("u2", password="pw")
        p = VideoProject.objects.create(user=other, title="x", model="m")
        r = self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {"files": [upload("a.mp4", make_clip())]})
        self.assertEqual(r.status_code, 404)

    # ---------- reorder / delete ----------
    def test_reorder_and_delete(self):
        p = self._generated_project(1)
        self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {
            "files": [upload("a.mp4", make_clip()), upload("b.mp4", make_clip())]})
        gen, a, b = p.scenes.all()
        r = self.client.post(reverse("videogen:api_clips_order", args=[p.pk]),
                             json.dumps({"order": [b.pk, gen.pk, a.pk]}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(list(p.scenes.values_list("pk", flat=True)), [b.pk, gen.pk, a.pk])

        bad = self.client.post(reverse("videogen:api_clips_order", args=[p.pk]),
                               json.dumps({"order": [b.pk, gen.pk]}), content_type="application/json")
        self.assertEqual(bad.status_code, 400)

        # ลบฉากที่ AI สร้างไม่ได้ ลบได้เฉพาะคลิปอัปโหลด
        self.assertEqual(self.client.post(reverse("videogen:api_clip_delete", args=[gen.pk])).status_code, 400)
        path = b.file.path
        self.assertEqual(self.client.post(reverse("videogen:api_clip_delete", args=[b.pk])).status_code, 200)
        self.assertFalse(os.path.exists(path))
        self.assertEqual([(s.pk, s.index) for s in p.scenes.all()], [(gen.pk, 0), (a.pk, 1)])

    def test_upload_scene_cannot_be_regenerated(self):
        p = self._generated_project(1)
        self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {"files": [upload("a.mp4", make_clip())]})
        up = p.scenes.get(source="upload")
        r = self.client.post(reverse("videogen:api_scene_regenerate", args=[up.pk]),
                             json.dumps({"prompt": "x"}), content_type="application/json")
        self.assertEqual(r.status_code, 400)

    # ---------- merge (generated + uploaded) through the worker ----------
    def test_merge_generated_and_uploaded_without_api_key(self):
        p = self._generated_project(1)  # Single + คลิปอัปโหลด → ต้องรวมเป็นวิดีโอเดียว
        self.client.post(reverse("videogen:api_clips_upload", args=[p.pk]), {
            "files": [upload("wide.mp4", make_clip(size="640x360", seconds=2, audio=False)),
                      upload("c.webm", make_clip(ext=".webm"), "video/webm")]})
        r = self.client.post(reverse("videogen:api_merge", args=[p.pk]))
        self.assertEqual(r.status_code, 200, r.content)
        p.refresh_from_db()
        self.assertEqual(p.status, VideoProject.Status.RUNNING)

        worker.process_project(p)  # ผู้ใช้นี้ไม่มี API key — รวมคลิปได้อยู่ดี
        p.refresh_from_db()
        self.assertEqual(p.status, VideoProject.Status.COMPLETED, p.error)
        self.assertTrue(p.final_file)
        info = media.probe(p.final_file.path)
        self.assertEqual((info["width"], info["height"]), (320, 240))  # ใช้ขนาดของคลิปแรก
        self.assertAlmostEqual(info["duration"], 4.0, delta=0.5)

        # จัดลำดับใหม่ → วิดีโอรวมเดิมถูกทำเครื่องหมายว่าไม่ตรงแล้ว
        ids = list(p.scenes.values_list("pk", flat=True))
        self.client.post(reverse("videogen:api_clips_order", args=[p.pk]),
                         json.dumps({"order": ids[::-1]}), content_type="application/json")
        p.refresh_from_db()
        self.assertTrue(p.config.get("final_stale"))
        self.client.post(reverse("videogen:api_merge", args=[p.pk]))
        worker.process_project(VideoProject.objects.get(pk=p.pk))
        p.refresh_from_db()
        self.assertFalse(p.config.get("final_stale"))
        self.assertEqual(p.status, VideoProject.Status.COMPLETED)

    def test_merge_needs_two_clips(self):
        p = self._generated_project(1)
        self.assertEqual(self.client.post(reverse("videogen:api_merge", args=[p.pk])).status_code, 400)

    # ---------- new upload-only project ----------
    def test_upload_only_project_and_pages(self):
        r = self.client.post(reverse("videogen:api_upload_create"), {
            "title": "My cut", "files": [upload("a.mp4", make_clip()), upload("b.mkv", make_clip(), "video/x-matroska")]})
        self.assertEqual(r.status_code, 200, r.content)
        p = VideoProject.objects.get(pk=r.json()["id"])
        self.assertEqual(p.model, UPLOAD_MODEL)
        self.assertEqual(p.status, VideoProject.Status.RUNNING)  # รวมอัตโนมัติ
        worker.process_project(p)
        p.refresh_from_db()
        self.assertEqual(p.status, VideoProject.Status.COMPLETED, p.error)

        page = self.client.get(reverse("videogen:project", args=[p.pk]))
        self.assertContains(page, "b.mkv")
        self.assertContains(page, "รวมคลิปทั้งหมด")
        clip = p.scenes.get(original_name="b.mkv")
        f = self.client.get(reverse("videogen:file", args=["scene", clip.pk]))
        self.assertEqual(f["Content-Type"], "video/x-matroska")
        self.assertEqual(self.client.get(reverse("videogen:zip", args=[p.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("videogen:upload")).status_code, 200)
        self.assertEqual(self.client.get(reverse("videogen:index") + f"?from={p.pk}").status_code, 200)

    def test_upload_only_project_rejects_bad_files(self):
        r = self.client.post(reverse("videogen:api_upload_create"), {"files": [upload("a.txt", b"x")]})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(VideoProject.objects.exists())
