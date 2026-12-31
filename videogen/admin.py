from django.contrib import admin

from .models import EditPlan, RenderedVideo, Scene, VideoProject


class SceneInline(admin.TabularInline):
    model = Scene
    extra = 0
    fields = ("index", "source", "original_name", "status", "duration", "job_id", "cost", "error")
    readonly_fields = fields


@admin.register(VideoProject)
class VideoProjectAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "mode", "model", "status", "cost_total", "created_at")
    list_filter = ("mode", "status", "model")
    search_fields = ("title", "idea", "user__username")
    inlines = [SceneInline]


@admin.register(EditPlan)
class EditPlanAdmin(admin.ModelAdmin):
    list_display = ("project", "status", "edited", "model", "created_at", "applied_at")
    list_filter = ("status", "edited")
    search_fields = ("project__title", "brief", "project__user__username")
    raw_id_fields = ("project",)


@admin.register(RenderedVideo)
class RenderedVideoAdmin(admin.ModelAdmin):
    list_display = ("project", "version", "kind", "duration", "size", "created_at")
    list_filter = ("kind",)
    search_fields = ("project__title", "project__user__username")
    raw_id_fields = ("project", "edit_plan")
