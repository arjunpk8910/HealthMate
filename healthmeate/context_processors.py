from .models import Notification, UserProfile


def healthmate_globals(request):
    """Provide authenticated user profile and unread notifications to all templates."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}

    profile = UserProfile.objects.filter(user=request.user).first()
    notifications = list(Notification.objects.filter(user=request.user)[:6])
    unread_count = Notification.objects.filter(user=request.user, is_read=False).count()

    display_name = (
        profile.display_name
        if profile
        else (request.user.first_name or request.user.email or request.user.username)
    )
    first_name = display_name.split()[0] if display_name else "Member"
    initials = profile.initials if profile else (first_name[:2].upper() or "HM")

    avatar_url = profile.photo_url if profile else ""

    return {
        "user_profile": profile,
        "user_avatar_url": avatar_url,
        "user_display_name": display_name,
        "user_first_name": first_name,
        "user_initials": initials,
        "nav_notifications": notifications,
        "unread_notif_count": unread_count,
    }
