"""วิดีโอรวมที่มีอยู่ก่อนระบบประวัติ → เพิ่มเป็นเวอร์ชันแรกในประวัติของแต่ละงาน"""
from django.db import migrations


def backfill(apps, schema_editor):
    VideoProject = apps.get_model("videogen", "VideoProject")
    RenderedVideo = apps.get_model("videogen", "RenderedVideo")
    EditPlan = apps.get_model("videogen", "EditPlan")
    for p in VideoProject.objects.exclude(final_file="").iterator():
        try:
            size = p.final_file.size
        except (OSError, ValueError):
            continue  # ไฟล์หายไปแล้ว ไม่มีอะไรให้แสดง
        cfg = p.config or {}
        # project.error ที่พูดถึงแผน = รอบล่าสุดทิ้งแผนไปแล้วรวมแบบธรรมดา
        used_plan = bool(cfg.get("edit_plan")) and "รวมแบบต่อคลิปตามลำดับแทน" not in (p.error or "")
        plan = EditPlan.objects.filter(pk=cfg.get("edit_plan_id"), project=p).first() if used_plan else None
        RenderedVideo.objects.create(
            project=p, version=1, kind="ai_edit" if used_plan else "merge", edit_plan=plan,
            file=p.final_file.name, size=size, created_at=p.completed_at or p.updated_at)


class Migration(migrations.Migration):

    dependencies = [("videogen", "0010_renderedvideo")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
