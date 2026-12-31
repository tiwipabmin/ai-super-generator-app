"""ประวัติวิดีโอที่ตัดต่อเสร็จ — หน้ารวมทุกงาน และการลบเวอร์ชันเก่า (worker เป็นคนเพิ่มแถวหลัง render)"""
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from .models import RenderedVideo

PAGE_SIZE = 24


@login_required
@require_GET
def history_page(request):
    from .views import _sidebar

    mine = RenderedVideo.objects.filter(project__user=request.user)
    q = (request.GET.get("q") or "").strip()
    kind = request.GET.get("kind") if request.GET.get("kind") in RenderedVideo.Kind.values else ""
    qs = mine.select_related("project", "edit_plan")
    if q:
        qs = qs.filter(Q(project__title__icontains=q) | Q(edit_plan__brief__icontains=q))
    if kind:
        qs = qs.filter(kind=kind)
    return render(request, "videogen/history.html", {
        "projects": _sidebar(request.user),
        "page": Paginator(qs, PAGE_SIZE).get_page(request.GET.get("page")),
        "total": mine.count(),
        "total_size": mine.aggregate(s=Sum("size"))["s"] or 0,
        "q": q, "kind": kind, "kinds": RenderedVideo.Kind.choices,
    })


@login_required
@require_POST
def api_render_delete(request, pk):
    r = get_object_or_404(RenderedVideo.objects.select_related("project"), pk=pk, project__user=request.user)
    if r.is_current:
        return JsonResponse({"error": "เวอร์ชันนี้เป็นวิดีโอปัจจุบันของงาน ลบแยกไม่ได้ — ถ้าไม่ต้องการแล้วให้ลบทั้งงาน"}, status=400)
    r.delete()  # signal ลบไฟล์ให้
    return JsonResponse({"ok": True})
