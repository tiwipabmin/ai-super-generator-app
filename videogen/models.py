from django.conf import settings
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone as dj_timezone


UPLOAD_MODEL = "upload"  # ค่า VideoProject.model ของงานที่สร้างจากคลิปอัปโหลดล้วน (ไม่เรียก AI)


def project_upload_to(instance, filename):
    project = instance if isinstance(instance, VideoProject) else instance.project
    return f"videogen/{project.user_id}/{project.pk}/{filename}"


class VideoProject(models.Model):
    class Mode(models.TextChoices):
        SINGLE = "single", "Single Video"
        SERIES = "series", "Series Video"

    class Status(models.TextChoices):
        QUEUED = "queued", "รอคิว"
        RUNNING = "running", "กำลังสร้างวิดีโอ"
        MUSIC = "music", "กำลังสร้างเพลงประกอบ"
        STITCHING = "stitching", "กำลังรวมคลิป"
        COMPLETED = "completed", "เสร็จแล้ว"
        PARTIAL = "partial", "เสร็จบางส่วน"
        FAILED = "failed", "ล้มเหลว"
        CANCELLED = "cancelled", "ยกเลิกแล้ว"

    ACTIVE = (Status.QUEUED, Status.RUNNING, Status.MUSIC, Status.STITCHING)

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="video_projects")
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.SINGLE)
    title = models.CharField(max_length=200, default="วิดีโอใหม่")
    idea = models.TextField(blank=True, default="")
    model = models.CharField(max_length=200)
    config = models.JSONField(default=dict, blank=True)
    style_guide = models.TextField(blank=True, default="")
    music_prompt = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    error = models.TextField(blank=True, default="")
    final_file = models.FileField(upload_to=project_upload_to, blank=True)
    music_file = models.FileField(upload_to=project_upload_to, blank=True)
    first_frame = models.FileField(upload_to=project_upload_to, blank=True)
    cost_total = models.FloatField(default=0)
    seen = models.BooleanField(default=False)  # ผู้ใช้เปิดดูผลลัพธ์แล้วหรือยัง
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    @property
    def is_active(self):
        return self.status in self.ACTIVE

    @property
    def total_duration(self):
        return sum(s.duration for s in self.scenes.all())

    @property
    def is_upload_only(self):
        return self.model == UPLOAD_MODEL


class Scene(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "รอส่ง"
        SUBMITTED = "submitted", "ส่งแล้ว"
        IN_PROGRESS = "in_progress", "กำลังสร้าง"
        DOWNLOADING = "downloading", "กำลังดาวน์โหลด"
        COMPLETED = "completed", "เสร็จ"
        FAILED = "failed", "ล้มเหลว"
        CANCELLED = "cancelled", "ยกเลิก"

    class Source(models.TextChoices):
        GENERATED = "generated", "สร้างด้วย AI"
        UPLOAD = "upload", "อัปโหลดเอง"

    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name="scenes")
    index = models.PositiveIntegerField()
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.GENERATED)
    original_name = models.CharField(max_length=255, blank=True, default="")  # ชื่อไฟล์เดิมของคลิปที่อัปโหลด
    version = models.PositiveIntegerField(default=1)
    prompt = models.TextField()
    prompt_th = models.TextField(blank=True, default="")  # คำแปลไทยของ prompt (แสดงเมื่อชี้ที่ไอคอน)
    narration = models.TextField(blank=True, default="")
    final_prompt = models.TextField(blank=True, default="")  # prompt ที่ส่งจริง (รวมคำสั่งเสียง/สไตล์)
    duration = models.PositiveIntegerField(default=5)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    job_id = models.CharField(max_length=200, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    file = models.FileField(upload_to=project_upload_to, blank=True)
    cost = models.FloatField(null=True, blank=True)
    next_poll_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["index"]
        unique_together = [("project", "index")]

    def __str__(self):
        return f"{self.project_id}#{self.index}"

    @property
    def is_upload(self):
        return self.source == self.Source.UPLOAD


class ClipTranscript(models.Model):
    """ผลถอดเสียงพูดของคลิป เก็บไว้ใช้ซ้ำเพื่อไม่ให้เสียเงินซ้ำ — ใช้ได้เฉพาะเมื่อ file_name ตรงกับไฟล์ปัจจุบันของฉาก"""
    scene = models.ForeignKey(Scene, on_delete=models.CASCADE, related_name="transcripts")
    model = models.CharField(max_length=200)
    language = models.CharField(max_length=10)
    file_name = models.CharField(max_length=255)
    units = models.JSONField(default=list, blank=True)  # [{"start", "end", "text"}] เวลาในคลิปต้นฉบับ, [] = ไม่มีเสียงพูด
    cost = models.FloatField(default=0)
    created_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("scene", "model", "language")]

    def __str__(self):
        return f"{self.scene} {self.model} ({self.language})"


class SceneVersion(models.Model):
    """เวอร์ชันเก่าของฉาก — เก็บไว้เมื่อผู้ใช้แก้ prompt แล้วสร้างฉากใหม่ (กดกลับไปใช้ได้)"""

    scene = models.ForeignKey(Scene, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    prompt = models.TextField()
    prompt_th = models.TextField(blank=True, default="")
    narration = models.TextField(blank=True, default="")
    final_prompt = models.TextField(blank=True, default="")
    file = models.FileField(upload_to=project_upload_to, blank=True)
    cost = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField()  # เวลาที่คลิปเวอร์ชันนี้ถูกสร้าง
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-version"]

    @property
    def project(self):
        return self.scene.project


class PostCaption(models.Model):
    """ประวัติ "คำอธิบายสำหรับโพสต์" (ชื่อคลิป + description + แฮชแท็ก)
    project = None คือที่สร้างจากหน้าสร้างวิดีโอ (ยังไม่มีงาน)"""

    class Lang(models.TextChoices):
        TH = "th", "ไทย"
        EN = "en", "English"
        BOTH = "both", "ไทย + English"

    class Source(models.TextChoices):
        AI = "ai", "AI เขียน"
        EDITED = "edited", "แก้ไขเอง"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="post_captions")
    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, null=True, blank=True, related_name="captions")
    lang = models.CharField(max_length=8, choices=Lang.choices, default=Lang.TH)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.AI)
    title = models.CharField(max_length=200, blank=True, default="")
    description = models.TextField(blank=True, default="")
    hashtags = models.JSONField(default=list, blank=True)
    idea = models.TextField(blank=True, default="")  # ไอเดียตอนสร้าง (ใช้แสดงในประวัติของหน้าสร้าง)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def as_dict(self) -> dict:
        from django.utils import timezone
        return {
            "id": self.pk, "lang": self.lang, "source": self.source, "title": self.title,
            "description": self.description, "hashtags": list(self.hashtags or []), "idea": self.idea[:160],
            "created_at": timezone.localtime(self.created_at).strftime("%d/%m/%Y %H:%M"),
        }


class EditPlan(models.Model):
    """ประวัติแผนตัดต่อ AI (Auto-edit) ของแต่ละงาน — แผนที่ AI ร่าง และแผนที่ผู้ใช้แก้แล้วสั่งใช้จริง
    ส่วนต่างระหว่าง ai_plan กับ final_plan คือข้อมูลสำหรับเรียนรู้สไตล์การตัดต่อของผู้ใช้ภายหลัง
    (worker ยังอ่านแผนที่ใช้อยู่จาก project.config["edit_plan"] เหมือนเดิม)"""

    class Status(models.TextChoices):
        DRAFT = "draft", "ร่างจาก AI"
        APPLIED = "applied", "ใช้อยู่"
        REPLACED = "replaced", "ถูกแทนที่"
        CLEARED = "cleared", "ยกเลิกแล้ว"

    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name="edit_plans")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    brief = models.TextField(blank=True, default="")  # โจทย์ที่ผู้ใช้บอก AI
    selling_points = models.TextField(blank=True, default="")  # จุดขายของสินค้า หนึ่งบรรทัดต่อหนึ่งข้อ
    target_duration = models.FloatField(null=True, blank=True)
    model = models.CharField(max_length=200, blank=True, default="")  # โมเดลที่วางแผน
    scene_ids = models.JSONField(default=list, blank=True)  # id ฉากตามลำดับ clip index ในแผน
    ai_plan = models.JSONField(null=True, blank=True)  # แผนที่ AI ร่าง (ผ่านการตรวจแล้ว), null = ผู้ใช้เขียนเองผ่าน API
    final_plan = models.JSONField(null=True, blank=True)  # แผนที่สั่งใช้จริง
    edited = models.BooleanField(default=False)  # ผู้ใช้แก้แผนก่อนสั่งใช้
    created_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)  # เวลาที่ถูกแทนที่/ยกเลิก

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.project_id} plan #{self.pk} ({self.status})"

    @property
    def plan(self) -> dict | None:
        """แผนที่ควรแสดง/แก้ต่อ: ฉบับที่สั่งใช้ ถ้าไม่มีใช้ร่างของ AI"""
        return self.final_plan or self.ai_plan

    def as_dict(self) -> dict:
        from django.utils import timezone
        return {
            "id": self.pk, "status": self.status, "status_label": self.get_status_display(), "brief": self.brief,
            "selling_points": self.selling_points,
            "target_duration": self.target_duration, "model": self.model, "scene_ids": list(self.scene_ids or []),
            "plan": self.plan, "edited": self.edited, "by_ai": self.ai_plan is not None,
            "created_at": timezone.localtime(self.created_at).strftime("%d/%m/%Y %H:%M"),
        }


def close_applied_plans(project: VideoProject, status: str) -> None:
    """ปิดแผนที่ใช้อยู่ของงาน (ถูกแทนที่ด้วยแผนใหม่ หรือยกเลิกกลับไปต่อคลิปแบบเดิม)"""
    from django.utils import timezone
    project.edit_plans.filter(status=EditPlan.Status.APPLIED).update(status=status, closed_at=timezone.now())


class RenderedVideo(models.Model):
    """ประวัติวิดีโอที่ตัดต่อ/รวมคลิปเสร็จ — worker เพิ่มหนึ่งแถวทุกครั้งที่ render สำเร็จ และไม่ลบไฟล์ของรอบก่อน
    project.final_file ชี้ไฟล์เดียวกับเวอร์ชันที่ใช้อยู่ (ไม่ได้คัดลอกไฟล์ซ้ำ)"""

    class Kind(models.TextChoices):
        AI_EDIT = "ai_edit", "ตัดต่อด้วย AI"
        MERGE = "merge", "รวมคลิป"

    project = models.ForeignKey(VideoProject, on_delete=models.CASCADE, related_name="renders")
    version = models.PositiveIntegerField(default=1)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.MERGE)
    edit_plan = models.ForeignKey(EditPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name="renders")
    file = models.FileField(upload_to=project_upload_to)
    poster = models.FileField(upload_to=project_upload_to, blank=True)
    duration = models.FloatField(null=True, blank=True)  # วินาที, null = ไม่ทราบ (วิดีโอที่มีก่อนระบบประวัติ)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(default=dj_timezone.now)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.project_id} render v{self.version}"

    @property
    def is_current(self) -> bool:
        return bool(self.project.final_file) and self.file.name == self.project.final_file.name

    @property
    def duration_label(self) -> str:
        if not self.duration:
            return ""
        m, s = divmod(max(1, round(self.duration)), 60)
        return f"{m}:{s:02d}"


@receiver(post_delete, sender=RenderedVideo)
def _delete_render_files(sender, instance, **kwargs):
    for f in (instance.file, instance.poster):
        if f:
            f.delete(save=False)


def sfx_upload_to(instance, filename):
    return f"videogen/{instance.user_id}/sfx/{filename}"


class SoundEffect(models.Model):
    """เสียงเอฟเฟกต์ที่ผู้ใช้อัปโหลด ใช้ได้ทุกงานของตัวเอง — แผนตัดต่ออ้างด้วย "user:<id>" (เสียงที่มากับแอปอยู่ใน static/sfx)"""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sound_effects")
    name = models.CharField(max_length=80)
    file = models.FileField(upload_to=sfx_upload_to)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name

    @property
    def ref(self) -> str:
        return f"user:{self.pk}"


@receiver(post_delete, sender=SoundEffect)
@receiver(post_delete, sender=SceneVersion)
@receiver(post_delete, sender=Scene)
def _delete_scene_file(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


@receiver(post_delete, sender=VideoProject)
def _delete_project_files(sender, instance, **kwargs):
    for f in (instance.final_file, instance.music_file, instance.first_frame):
        if f:
            f.delete(save=False)
