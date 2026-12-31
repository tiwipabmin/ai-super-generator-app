"""ทดสอบประวัติวิดีโอที่ตัดต่อเสร็จ (RenderedVideo) — ใช้ ffmpeg จริงกับคลิปสั้น ๆ"""
import importlib
import json
import os
import shutil
import tempfile

from django.apps import apps
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User

from . import worker
from .models import EditPlan, RenderedVideo, Scene, VideoProject
from .tests import make_clip

_MEDIA = tempfile.mkdtemp(prefix="vg-test-history-")


@override_settings(MEDIA_ROOT=_MEDIA, VIDEO_WORKER_AUTOSTART=False)
class RenderHistoryTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(_MEDIA, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(os.path.join(_MEDIA, "videogen"), ignore_errors=True)
        self.user = User.objects.create_user("h1", password="pw", role=User.Role.PRO)
        self.client.force_login(self.user)
        self.project = self._project(self.user, 2)

    def _project(self, user, clips, mode=VideoProject.Mode.SERIES, title="รีวิวสินค้า"):
        p = VideoProject.objects.create(user=user, mode=mode, title=title, model="some/model",
                                        status=VideoProject.Status.COMPLETED)
        for i in range(clips):
            s = Scene(project=p, index=i, prompt=f"scene {i}", duration=1, status=Scene.Status.COMPLETED)
            s.file.save(f"scene_{i + 1:02d}.mp4", ContentFile(make_clip()), save=False)
            s.save()
        return p

    def _post(self, name, pk, data=None):
        return self.client.post(reverse(name, args=[pk]), json.dumps(data or {}), content_type="application/json")

    def _render(self, project=None):
        project = project or self.project
        worker.process_project(VideoProject.objects.get(pk=project.pk))
        project.refresh_from_db()
        self.assertEqual(project.status, VideoProject.Status.COMPLETED, project.error)

    def _merge(self):
        self.assertEqual(self._post("videogen:api_merge", self.project.pk).status_code, 200)
        self._render()

    def test_every_render_is_kept(self):
        self._merge()
        plan = EditPlan.objects.create(project=self.project, brief="ตัดให้กระชับ", ai_plan={"segments": [{"clip": 0}]},
                                       scene_ids=list(self.project.scenes.values_list("pk", flat=True)))
        r = self._post("videogen:api_edit_plan_apply", self.project.pk,
                       {"plan": {"segments": [{"clip": 0}]}, "plan_id": plan.pk})
        self.assertEqual(r.status_code, 200, r.content)
        self._render()

        new, old = self.project.renders.select_related("project")
        self.assertEqual([(old.version, old.kind), (new.version, new.kind)], [(1, "merge"), (2, "ai_edit")])
        self.assertEqual(new.edit_plan, plan)
        self.assertNotEqual(old.file.name, new.file.name)
        self.assertTrue(os.path.exists(old.file.path))  # ไฟล์รอบก่อนต้องไม่หาย
        self.assertTrue(new.is_current)
        self.assertFalse(old.is_current)
        self.assertAlmostEqual(old.duration, 2.0, delta=0.4)
        self.assertEqual((new.width, new.height), (320, 240))
        for kind, ctype in (("render", "video/mp4"), ("poster", "image/jpeg")):
            f = self.client.get(reverse("videogen:file", args=[kind, old.pk]))
            self.assertEqual((f.status_code, f["Content-Type"]), (200, ctype))
            f.close()

        page = self.client.get(reverse("videogen:history"))
        self.assertContains(page, "ตัดให้กระชับ")
        self.assertEqual(len(page.context["page"].object_list), 2)
        for query, n in (("?kind=ai_edit", 1), ("?q=กระชับ", 1), ("?q=รีวิว", 2), ("?q=ไม่มีคำนี้", 0)):
            page = self.client.get(reverse("videogen:history") + query)
            self.assertEqual(len(page.context["page"].object_list), n, query)
        self.assertContains(self.client.get(reverse("videogen:project", args=[self.project.pk])), "2 เวอร์ชัน")

    def test_fallback_render_is_recorded_as_merge(self):
        self.project.config = {"edit_plan": {"segments": [{"clip": 0}]}, "edit_plan_scenes": [999999]}
        self.project.status = VideoProject.Status.RUNNING
        self.project.save()
        self._render()
        self.assertEqual(self.project.renders.get().kind, "merge")

    def test_delete_old_version_only(self):
        self._merge()
        self._merge()
        new, old = self.project.renders.all()
        path = old.file.path
        self.assertEqual(self._post("videogen:api_render_delete", new.pk).status_code, 400)
        self.assertEqual(self._post("videogen:api_render_delete", old.pk).status_code, 200)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(new.file.path))

    def test_deleting_project_removes_all_files(self):
        self._merge()
        self._merge()
        paths = [f.path for r in self.project.renders.all() for f in (r.file, r.poster)]
        self.project.delete()
        self.assertEqual([p for p in paths if os.path.exists(p)], [])

    def test_clearing_single_clip_edit_keeps_history(self):
        p = self._project(self.user, 1, VideoProject.Mode.SINGLE)
        self._post("videogen:api_edit_plan_apply", p.pk, {"plan": {"segments": [{"clip": 0}]}})
        self._render(p)
        self.assertEqual(self._post("videogen:api_edit_plan_apply", p.pk, {"clear": True}).status_code, 200)
        self._render(p)
        self.assertFalse(p.final_file)
        self.assertTrue(os.path.exists(p.renders.get().file.path))

    def test_other_users_cannot_see_or_delete(self):
        self._merge()
        self._merge()
        old = self.project.renders.last()
        self.client.force_login(User.objects.create_user("h2", password="pw"))
        self.assertEqual(self.client.get(reverse("videogen:history")).context["total"], 0)
        for kind in ("render", "poster"):
            self.assertEqual(self.client.get(reverse("videogen:file", args=[kind, old.pk])).status_code, 404)
        self.assertEqual(self._post("videogen:api_render_delete", old.pk).status_code, 404)
        self.assertTrue(RenderedVideo.objects.filter(pk=old.pk).exists())

    def test_backfill_existing_finals(self):
        self._merge()
        name = self.project.final_file.name
        RenderedVideo.objects.all()._raw_delete("default")  # จำลองข้อมูลก่อนมีระบบประวัติ (ไฟล์ยังอยู่)
        importlib.import_module("videogen.migrations.0011_backfill_renders").backfill(apps, None)
        r = self.project.renders.get()
        self.assertEqual((r.file.name, r.version, r.kind), (name, 1, "merge"))
        self.assertGreater(r.size, 0)
        self.assertContains(self.client.get(reverse("videogen:history")), "<video src=")
