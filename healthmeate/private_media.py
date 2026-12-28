from pathlib import Path, PurePosixPath

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.views.decorators.cache import never_cache

from .models import UserProfile


@never_cache
@login_required
def private_media(request, path):
    """Only serve the requesting member's uploads, plus staff directory portraits."""
    parts = PurePosixPath(path).parts
    if ".." in parts or "\\" in path:
        raise Http404
    if len(parts) == 2 and parts[0] == "profile_photos":
        profiles = UserProfile.objects.filter(profile_photo=path)
        if not request.user.is_staff:
            profiles = profiles.filter(user=request.user)
        if not profiles.exists():
            raise Http404
    elif len(parts) != 3 or parts[:2] != ("prescriptions", f"user_{request.user.pk}"):
        raise Http404
    root = Path(settings.MEDIA_ROOT).resolve()
    upload = root.joinpath(*parts).resolve()
    if not upload.is_relative_to(root) or not upload.is_file():
        raise Http404
    response = FileResponse(upload.open("rb"))
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return response
