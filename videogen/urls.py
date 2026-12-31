from django.urls import path

from . import clips, history, sfx, stt, views

app_name = "videogen"

urlpatterns = [
    path("", views.index, name="index"),
    path("p/<int:pk>/", views.project_detail, name="project"),
    path("file/<str:kind>/<int:pk>/", views.file_view, name="file"),
    path("api/models/", views.api_models, name="api_models"),
    path("api/assist/", views.api_assist, name="api_assist"),
    path("api/create/", views.api_create, name="api_create"),
    path("api/badge/", views.api_badge, name="api_badge"),
    path("api/projects/<int:pk>/", views.api_status, name="api_status"),
    path("api/projects/<int:pk>/cancel/", views.api_cancel, name="api_cancel"),
    path("api/projects/<int:pk>/retry/", views.api_retry, name="api_retry"),
    path("api/projects/<int:pk>/edit-plan/", views.api_edit_plan, name="api_edit_plan"),
    path("api/projects/<int:pk>/edit-plan/apply/", views.api_edit_plan_apply, name="api_edit_plan_apply"),
    path("api/projects/<int:pk>/delete/", views.api_delete, name="api_delete"),
    path("api/projects/<int:pk>/rename/", views.api_rename, name="api_rename"),
    path("api/assist-scene/", views.api_assist_scene, name="api_assist_scene"),
    path("api/assist-description/", views.api_assist_description, name="api_assist_description"),
    path("api/captions/", views.api_captions, name="api_captions"),
    path("api/captions/save/", views.api_caption_save, name="api_caption_save"),
    path("api/captions/<int:pk>/delete/", views.api_caption_delete, name="api_caption_delete"),
    path("api/translate/", views.api_translate, name="api_translate"),
    path("api/scenes/<int:pk>/regenerate/", views.api_scene_regenerate, name="api_scene_regenerate"),
    path("api/versions/<int:pk>/restore/", views.api_scene_restore, name="api_scene_restore"),
    # คลิปจากภายนอก (อัปโหลด / จัดลำดับ / รวม)
    path("upload/", clips.upload_page, name="upload"),
    path("api/upload/", clips.api_upload_create, name="api_upload_create"),
    path("api/projects/<int:pk>/clips/upload/", clips.api_clips_upload, name="api_clips_upload"),
    path("api/projects/<int:pk>/clips/order/", clips.api_clips_order, name="api_clips_order"),
    path("api/projects/<int:pk>/merge/", clips.api_merge, name="api_merge"),
    path("api/clips/<int:pk>/delete/", clips.api_clip_delete, name="api_clip_delete"),
    # ประวัติวิดีโอที่ตัดต่อเสร็จ
    path("history/", history.history_page, name="history"),
    path("api/renders/<int:pk>/delete/", history.api_render_delete, name="api_render_delete"),
    # เสียงเอฟเฟกต์ของผู้ใช้ (ใช้ในการตัดต่อด้วย AI)
    path("api/sfx/upload/", sfx.api_upload, name="api_sfx_upload"),
    path("api/sfx/<int:pk>/delete/", sfx.api_delete, name="api_sfx_delete"),
    # ถอดเสียงพูดเป็นซับ
    path("api/scenes/<int:pk>/transcribe/", stt.api_transcribe, name="api_transcribe"),
    path("api/projects/<int:pk>/speech-subtitles/", stt.api_speech_subtitles, name="api_speech_subtitles"),
    path("zip/<int:pk>/", views.download_zip, name="zip"),
]
