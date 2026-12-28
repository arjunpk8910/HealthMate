"""Read-only, anonymous previews. Member views keep their login_required checks."""
from functools import wraps

from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.middleware.csrf import rotate_token
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import Doctor


@never_cache
@require_POST
def start_guest(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    if request.POST.get("confirm") != "yes":
        return HttpResponseBadRequest("Confirm guest access to continue.")
    request.session.flush()
    rotate_token(request)
    request.session["guest"] = True
    request.session.set_expiry(3600)
    return redirect("dashboard")


def guest_preview(member_view):
    @wraps(member_view)
    @never_cache
    def preview(request, *args, **kwargs):
        if request.user.is_authenticated or not request.session.get("guest"):
            return member_view(request, *args, **kwargs)
        if request.method not in ("GET", "HEAD"):
            return HttpResponseForbidden("Register to save changes.")
        page = request.resolver_match.url_name
        context = {
            "guest": True,
            "active_page": page,
            "user_display_name": "Guest User",
            "user_initials": "G",
        }
        if page == "dr_booking":
            context["doctors"] = Doctor.objects.values("name", "specialty", "hospital", "location", "avatar")
        return render(request, "healthmeate/guest.html", context)

    return preview
