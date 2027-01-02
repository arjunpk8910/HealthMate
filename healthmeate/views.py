from datetime import date, datetime, time, timedelta
from pathlib import Path
import logging
import re
import secrets
from urllib.parse import unquote, urlencode

import requests as http_requests

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import (
    authenticate,
    get_user_model,
    login as auth_login,
    logout as auth_logout,
    update_session_auth_hash,
)
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.contrib.auth.tokens import default_token_generator
from django.dispatch import receiver
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.mail import send_mail
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import url_has_allowed_host_and_scheme, urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from .guest import guest_preview
from .models import (
    Appointment,
    Doctor,
    HealthReport,
    MedicineSchedule,
    Notification,
    UserProfile,
    WorkoutRoutine,
)
from .services.symptom_assessment import RULES, normalize_symptom
from .services.gemini_api import VisionUnavailable
from .services.health_bot import (
    extract_prescription_items, generate_health_reply, manual_schedule_items,
    manual_schedule_rows, prescription_time, validate_prescription_schedule,
)
from .services.google_calendar import (
    CALENDAR_WRITE_SCOPES,
    RECONNECT as CALENDAR_RECONNECT,
    GOOGLE_CALENDAR_SCOPE,
    delete_appointment_event,
    delete_medicine_event,
    disconnect_google_calendar,
    has_google_calendar_tokens,
    sync_appointment_event,
    sync_medicine_event,
    sync_pending_medicines,
    sync_user_pending_calendar_items,
)
from .services.health_data import (
    SPECIALTIES,
    active_medicines,
    upcoming_appointments,
    build_welcome_chat_message,
    compute_weekly_stats,
    ensure_doctors_seeded,
    provision_user_health_data,
    sync_today_workout_log,
)
from .services.pdf_service import build_report_pdf, build_workouts_pdf

User = get_user_model()


def _format_human_time():
    return timezone.localtime().strftime("%I:%M %p").lstrip("0").lower()


def _get_active_appointment(user):
    return upcoming_appointments(user).first()


# ---------------------------------------------------------------------------
# Authentication Views (Opening Pages)
# ---------------------------------------------------------------------------


def _password_validation_error(password, user):
    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        return " ".join(exc.messages)
    return None


def _change_password(request):
    user = request.user
    if user.has_usable_password() and not user.check_password(request.POST.get("current_password", "")):
        messages.error(request, "Current password is incorrect.")
        return

    password = request.POST.get("new_password", "")
    error = _password_validation_error(password, user)
    if error:
        messages.error(request, error)
    elif password != request.POST.get("confirm_password", ""):
        messages.error(request, "New passwords do not match.")
    else:
        user.set_password(password)
        user.save(update_fields=["password"])
        update_session_auth_hash(request, user)
        messages.success(request, "Password changed successfully. You are still logged in.")


@never_cache
@ensure_csrf_cookie
def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    next_url = request.GET.get("next") or request.POST.get("next") or ""
    email_value = ""

    if request.method == "POST":
        email_value = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")

        if not email_value or not password:
            messages.error(request, "Please enter both your email address and password.")
        else:
            matched_user = User.objects.filter(
                Q(email__iexact=email_value) | Q(username__iexact=email_value)
            ).first()
            user = None
            if matched_user:
                user = authenticate(request, username=matched_user.username, password=password)

            if user is not None and user.is_active:
                auth_login(request, user)
                provision_user_health_data(user)
                if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                    return redirect(next_url)
                return redirect("dashboard")

            messages.error(request, "Invalid email address or password.")

    return render(
        request,
        "healthmeate/auth_login.html",
        {"email_value": email_value, "next_url": next_url},
    )


@never_cache
@ensure_csrf_cookie
def register_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    full_name = ""
    email_value = ""

    if request.method == "POST":
        full_name = request.POST.get("full_name", "").strip()
        email_value = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")

        error = None
        if not full_name:
            error = "Please enter your full name."
        elif not email_value:
            error = "Please enter your email address."
        else:
            try:
                validate_email(email_value)
            except ValidationError:
                error = "Please enter a valid email address."

        user_fields = {"username": email_value, "email": email_value, "first_name": full_name[:30]}
        if not error:
            error = _password_validation_error(password, User(**user_fields))

        if not error and User.objects.filter(Q(email__iexact=email_value) | Q(username__iexact=email_value)).exists():
            error = "An account with this email already exists. Please login."

        if error:
            messages.error(request, error)
        else:
            user = User.objects.create_user(password=password, **user_fields)
            provision_user_health_data(user, full_name=full_name)
            auth_login(request, user)
            messages.success(request, f"Welcome to HealthMate, {full_name.split()[0]}! Connect Google Calendar or skip to continue.")
            return redirect("connect_google")

    return render(
        request,
        "healthmeate/auth_register.html",
        {"full_name": full_name, "email_value": email_value},
    )


@never_cache
@ensure_csrf_cookie
def forgot_password_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    email_value = ""
    sent = False
    dev_reset_url = None

    if request.method == "POST":
        email_value = request.POST.get("email", "").strip().lower()
        if not email_value:
            messages.error(request, "Please enter your email address.")
        else:
            try:
                validate_email(email_value)
                user = User.objects.filter(
                    Q(email__iexact=email_value) | Q(username__iexact=email_value),
                    is_active=True,
                ).first()
                sent = True
                if user:
                    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
                    token = default_token_generator.make_token(user)
                    reset_path = reverse("reset_password", kwargs={"uidb64": uidb64, "token": token})
                    reset_url = request.build_absolute_uri(reset_path)
                    send_mail(
                        subject="HealthMate Password Reset",
                        message=(
                            f"Hi {user.first_name or user.email},\n\n"
                            f"Use the link below to reset your HealthMate password:\n{reset_url}\n\n"
                            "If you did not request this, you can safely ignore this email."
                        ),
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[user.email or email_value],
                        fail_silently=True,
                    )
                    if settings.DEBUG:
                        dev_reset_url = reset_url
            except ValidationError:
                messages.error(request, "Please enter a valid email address.")

    return render(
        request,
        "healthmeate/auth_forgot_password.html",
        {
            "email_value": email_value,
            "sent": sent,
            "dev_reset_url": dev_reset_url,
        },
    )


@never_cache
@ensure_csrf_cookie
def reset_password_view(request, uidb64, token):
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    valid_link = user is not None and default_token_generator.check_token(user, token)

    if request.method == "POST" and valid_link:
        password = request.POST.get("password", "")
        confirm_password = request.POST.get("confirm_password", "")
        error = _password_validation_error(password, user)
        if error:
            messages.error(request, error)
        elif password != confirm_password:
            messages.error(request, "Passwords do not match.")
        else:
            user.set_password(password)
            user.save(update_fields=["password"])
            messages.success(request, "Your password has been reset successfully. Please login.")
            return redirect("login")

    return render(
        request,
        "healthmeate/auth_reset_password.html",
        {"valid_link": valid_link},
    )


_PRESCRIPTION_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".pdf"}


def _prescription_storage(uid):
    folder = f"prescriptions/user_{uid}/"
    return FileSystemStorage(location=Path(settings.MEDIA_ROOT) / folder,
                             base_url=f"{settings.MEDIA_URL}{folder}")


def _remove_chat_uploads(session, uid):
    """Only remove this chat's files, including legacy uploads with user-supplied filenames."""
    storage = _prescription_storage(uid)
    directory = Path(storage.location)
    retry_key = f"bot_cleanup_{uid}"
    names = set(session.pop(retry_key, []))
    for row in session.get("bot_chat_history") or []:
        if not isinstance(row, dict) or row.get("msg_type") != "prescription_upload":
            continue
        url = row.get("file_url")
        if not isinstance(url, str) or not url.startswith(storage.base_url):
            continue
        # The original display name may differ after sanitization or a collision.
        name = unquote(url[len(storage.base_url):])
        if storage.url(name) == url:
            names.add(name)
    failed = []
    for name in names:
        if (not isinstance(name, str) or "/" in name or "\\" in name or "\x00" in name
                or Path(name).suffix.lower() not in _PRESCRIPTION_EXTENSIONS):
            continue
        try:
            if directory.is_symlink() or directory.parent.is_symlink():
                raise OSError("Unexpected prescription directory link")
            (directory / name).unlink(missing_ok=True)
        except OSError:
            failed.append(name)
    if failed:
        session[retry_key] = failed
        logging.getLogger(__name__).warning("Could not remove %d chat uploads", len(failed))


def _clear_bot_session(request, user=None):
    """Remove all temporary AI Health Bot chat history and state from the session."""
    if not request or not hasattr(request, "session"):
        return
    uid = getattr(user, "id", None) or getattr(getattr(request, "user", None), "id", None)
    if uid:
        _remove_chat_uploads(request.session, uid)
        request.session.pop(f"bot_started_{uid}", None)
        request.session.pop(f"bot_state_{uid}", None)
    for key in ("bot_chat_history", "bot_started", "bot_state", "pending_prescription_reminders"):
        request.session.pop(key, None)


@receiver(user_logged_out)
def _on_user_logged_out(sender, request, user, **kwargs):
    _clear_bot_session(request, user=user)


@receiver(user_logged_in)
def _on_user_logged_in(sender, request, user, **kwargs):
    if request and request.session.pop("guest", None):
        request.session.set_expiry(None)
    _clear_bot_session(request, user=user)


@never_cache
def logout_view(request):
    if not request.user.is_authenticated and request.session.get("guest"):
        request.session.flush()
        return redirect("login")
    _clear_bot_session(request, user=request.user)
    if request.user.is_authenticated:
        auth_logout(request)
    messages.info(request, "You have been logged out safely.")
    return redirect("login")


@login_required
def connect_google_view(request):
    """Step 4 onboarding: Connect Google Calendar (via Google OAuth) or Skip for Now."""
    profile = provision_user_health_data(request.user)
    if request.method == "POST":
        action = request.POST.get("action", "skip")
        if action == "connect":
            if getattr(settings, "GOOGLE_CLIENT_ID", "").strip() and getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip():
                return redirect("google_calendar_connect")
            messages.error(
                request,
                "Google OAuth credentials are not configured in .env. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to connect Google Calendar.",
            )
            return redirect("connect_google")
        profile.google_calendar_connected = False
        profile.save(update_fields=["google_calendar_connected"])
        messages.info(request, "You can connect Google Calendar anytime from your Dashboard or Settings.")
        return redirect("dashboard")

    return render(
        request,
        "healthmeate/auth_connect_google.html",
        {"profile": profile, "calendar_tokens_active": has_google_calendar_tokens(request.user)},
    )


def _store_google_tokens(profile, token_data: dict) -> bool:
    """Only replace a Calendar connection with a verified event-writing grant."""
    scopes = str(token_data.get("scope") or "").split()
    access = token_data.get("access_token")
    refresh = token_data.get("refresh_token") or profile.google_refresh_token
    if (not CALENDAR_WRITE_SCOPES.intersection(scopes) or not isinstance(access, str)
            or not access.strip() or not isinstance(refresh, str) or not refresh.strip()):
        return False
    try:
        lifetime = int(token_data["expires_in"])
        if lifetime <= 0:
            return False
        expiry = timezone.now() + timedelta(seconds=lifetime)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    profile.google_access_token = access.strip()
    profile.google_refresh_token = refresh.strip()
    profile.google_token_expiry = expiry
    profile.google_calendar_connected = True
    profile.save(update_fields=[
        "google_access_token", "google_refresh_token", "google_token_expiry", "google_calendar_connected",
    ])
    return True


def _get_google_redirect_uri(request, route_name="google_oauth_callback"):
    """Strictly use the configured OAuth redirect URI so it matches Google Cloud Console."""
    if route_name == "google_oauth_callback":
        configured = getattr(settings, "GOOGLE_OAUTH_REDIRECT_URI", "").strip()
    else:
        configured = getattr(settings, "GOOGLE_REDIRECT_URI", "").strip()
    if configured:
        return configured
    return request.build_absolute_uri(reverse(route_name))


def _make_oauth_state(origin: str) -> str:
    signer = TimestampSigner(salt="healthmate-google-oauth")
    return signer.sign(f"{origin}:{secrets.token_urlsafe(16)}")


def _verify_oauth_state(state: str, expected_state: str | None) -> tuple[bool, str]:
    if not state or not expected_state:
        return False, "login"
    signer = TimestampSigner(salt="healthmate-google-oauth")
    try:
        unsigned = signer.unsign(state, max_age=600)
        parts = unsigned.rsplit(":", 1)
        origin = parts[0] if len(parts) == 2 else "login"
        if not secrets.compare_digest(state, expected_state):
            return False, "login"
        return True, origin
    except (BadSignature, SignatureExpired):
        return False, "login"


def google_oauth_login(request):
    """Redirect the user to Google's OAuth 2.0 account selector & consent screen."""
    if request.user.is_authenticated:
        return redirect("dashboard")

    origin = request.GET.get("origin", "login")
    fallback_route = "register" if origin == "register" else "login"

    client_id = getattr(settings, "GOOGLE_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        messages.error(
            request,
            "Google Sign-In is not configured yet. Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET "
            "to your .env file (or config/settings.py) and restart the server.",
        )
        return redirect(fallback_route)

    state = _make_oauth_state(fallback_route)
    request.session["google_oauth_state"] = state
    request.session["google_oauth_origin"] = fallback_route

    next_url = request.GET.get("next", "").strip()
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        request.session["google_oauth_next"] = next_url
    else:
        request.session.pop("google_oauth_next", None)

    params = {
        "client_id": client_id,
        "redirect_uri": _get_google_redirect_uri(request, "google_oauth_callback"),
        "response_type": "code",
        "scope": f"openid email profile {GOOGLE_CALENDAR_SCOPE}",
        "access_type": "offline",
        "prompt": "select_account consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"
    return redirect(auth_url)


def google_oauth_callback(request):
    """Handle Google OAuth 2.0 callback, verify identity, and sign in or create HealthMate user."""
    # A single registered redirect URI can serve both flows. The Calendar handler
    # still verifies the signed, user-bound state and consumes it exactly once.
    if request.GET.get("state") and request.GET["state"] == request.session.get("google_cal_state"):
        return google_calendar_callback(request)
    session_origin = request.session.pop("google_oauth_origin", None)
    state = request.GET.get("state", "")
    expected_state = request.session.pop("google_oauth_state", None)
    state_ok, signed_origin = _verify_oauth_state(state, expected_state)
    fallback_route = session_origin or signed_origin

    if request.GET.get("error"):
        messages.error(request, "Google sign-in was cancelled or denied.")
        return redirect(fallback_route)

    if not state_ok:
        messages.error(request, "Invalid Google sign-in session state. Please try again.")
        return redirect(fallback_route)

    code = request.GET.get("code", "").strip()
    if not code:
        messages.error(request, "Google authorization code was missing. Please try again.")
        return redirect(fallback_route)

    client_id = getattr(settings, "GOOGLE_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        messages.error(request, "Google OAuth credentials are missing in settings.")
        return redirect(fallback_route)

    try:
        token_resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": _get_google_redirect_uri(request),
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        token_data = token_resp.json()
        if token_resp.status_code != 200 or "access_token" not in token_data:
            messages.error(request, "Could not complete Google authentication. Please try again.")
            return redirect(fallback_route)

        userinfo = {}
        ui_resp = http_requests.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {token_data['access_token']}"},
            timeout=10,
        )
        if ui_resp.status_code == 200:
            userinfo = ui_resp.json()
        elif token_data.get("id_token"):
            from google.auth.transport import requests as google_auth_requests
            from google.oauth2 import id_token as google_id_token

            userinfo = google_id_token.verify_oauth2_token(
                token_data["id_token"],
                google_auth_requests.Request(),
                client_id,
            )
    except Exception:
        messages.error(request, "Unable to verify your Google account right now. Please try again.")
        return redirect(fallback_route)

    google_sub = str(userinfo.get("sub", "")).strip()
    email = str(userinfo.get("email", "")).strip().lower()
    if not email or not userinfo.get("email_verified", True):
        messages.error(request, "Your Google account did not provide a verified email address.")
        return redirect(fallback_route)

    full_name = str(userinfo.get("name", "")).strip() or email.split("@")[0].title()
    first_name = str(userinfo.get("given_name", "")).strip() or full_name.split()[0]
    family_name = str(userinfo.get("family_name", "")).strip()
    picture = str(userinfo.get("picture", "")).strip()

    user = None
    if google_sub:
        linked_profile = UserProfile.objects.select_related("user").filter(google_sub=google_sub).first()
        if linked_profile:
            user = linked_profile.user
    if user is None:
        user = User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email)).first()

    if user:
        if not user.is_active:
            messages.error(request, "This account is currently inactive.")
            return redirect("login")
        auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        profile = provision_user_health_data(user, full_name=full_name)
        updated_fields = []
        if google_sub and not profile.google_sub:
            profile.google_sub = google_sub
            updated_fields.append("google_sub")
        if picture and profile.avatar_url != picture:
            profile.avatar_url = picture
            updated_fields.append("avatar_url")
        if updated_fields:
            profile.save(update_fields=updated_fields)
        if _store_google_tokens(profile, token_data):
            sync_user_pending_calendar_items(user)
        messages.success(request, f"Welcome back, {first_name}!")
    else:
        user = User.objects.create_user(
            username=email,
            email=email,
            password=None,
            first_name=first_name[:30],
            last_name=family_name[:30],
        )
        user.set_unusable_password()
        user.save()
        profile = provision_user_health_data(user, full_name=full_name)
        profile.google_sub = google_sub
        profile.avatar_url = picture
        profile.save(update_fields=["google_sub", "avatar_url"])
        _store_google_tokens(profile, token_data)
        auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        messages.success(request, f"Welcome to HealthMate, {first_name}!")

    next_url = request.session.pop("google_oauth_next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("dashboard")


@login_required
def google_calendar_connect(request):
    """Authorize the logged-in user's personal Google Calendar for native reminder notifications."""
    next_url = request.GET.get("next", "").strip()
    if next_url.startswith("/") and not next_url.startswith("//"):
        request.session["google_cal_next"] = next_url
    else:
        next_url = ""
        request.session.pop("google_cal_next", None)

    client_id = getattr(settings, "GOOGLE_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        messages.error(request, "Google OAuth credentials are not configured in .env.")
        return redirect(next_url or "dashboard")

    state = _make_oauth_state(f"cal:{request.user.pk}")
    request.session["google_cal_state"] = state
    params = {
        "client_id": client_id,
        "redirect_uri": _get_google_redirect_uri(request, "google_calendar_callback"),
        "response_type": "code",
        "scope": GOOGLE_CALENDAR_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}")


@login_required
def google_calendar_callback(request):
    """Store Google Calendar tokens for the user and sync any pending appointments & medicine reminders."""
    next_url = request.session.pop("google_cal_next", "")
    safe_next = next_url if (next_url.startswith("/") and not next_url.startswith("//")) else "dashboard"

    if request.GET.get("error"):
        messages.error(request, "Google Calendar authorization was cancelled.")
        return redirect(safe_next)

    state = request.GET.get("state", "")
    expected_state = request.session.pop("google_cal_state", None)
    state_ok, state_payload = _verify_oauth_state(state, expected_state)

    target_user = request.user
    if not state_ok or state_payload != f"cal:{target_user.pk}":
        messages.error(request, "Invalid Google Calendar session state. Please sign in and try again.")
        return redirect(safe_next)

    code = request.GET.get("code", "").strip()
    client_id = getattr(settings, "GOOGLE_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip()
    if not code or not client_id or not client_secret:
        messages.error(request, "Missing Google Calendar authorization details.")
        return redirect(safe_next)

    try:
        token_resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": _get_google_redirect_uri(request, "google_calendar_callback"),
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        token_data = token_resp.json()
        if token_resp.status_code != 200 or "access_token" not in token_data:
            messages.error(request, "Could not connect Google Calendar. Please try again.")
            return redirect(safe_next)
    except Exception:
        messages.error(request, "Unable to reach Google Calendar right now.")
        return redirect(safe_next)

    profile = provision_user_health_data(target_user)
    if not _store_google_tokens(profile, token_data):
        messages.error(request, "Reconnect Google Calendar and grant offline access to edit events.")
        return redirect(safe_next)

    synced_appts, synced_meds = sync_user_pending_calendar_items(target_user)
    total_synced = synced_appts + synced_meds
    if total_synced > 0:
        messages.success(
            request,
            f"Google Calendar connected! Synced {synced_meds} medicine alarm(s) and {synced_appts} appointment(s) to your personal calendar.",
        )
    else:
        messages.success(request, "Google Calendar connected. Use Sync to Calendar on saved prescriptions to send reminders.")
    return redirect(safe_next)


# ---------------------------------------------------------------------------
# Core Application Views (Protected + MySQL Backed)
# ---------------------------------------------------------------------------


@guest_preview
@login_required
def dashboard(request):
    profile = provision_user_health_data(request.user)
    medicines = list(active_medicines(request.user, timezone.localdate()))
    booking = _get_active_appointment(request.user)
    reports = list(HealthReport.objects.filter(user=request.user)[:5])

    context = {
        "active_page": "dashboard",
        "user_name": profile.first_name_display,
        "profile": profile,
        "calendar_tokens_active": has_google_calendar_tokens(request.user),
        "booking": booking,
        "medicines": medicines,
        "heart_rate": profile.heart_rate if profile.heart_rate is not None else "--",
        "heart_rate_status": profile.heart_rate_status,
        "steps": profile.steps_formatted,
        "step_goal": profile.step_goal_formatted,
        "steps_percent": profile.steps_percent,
        "steps_deg": profile.steps_deg,
        "sleep_duration": profile.sleep_duration,
        "sleep_quality": profile.sleep_quality_label,
        "sleep_score": f"{profile.sleep_score}% score" if profile.sleep_score is not None else "Log sleep to see score",
        "reports": reports,
    }
    return render(request, "healthmeate/dashboard.html", context)


@never_cache
@require_POST
def manual_medicine_sync(request):
    if not request.user.is_authenticated:
        return JsonResponse({
            "success": False, "synced": 0, "skipped": 0, "failed": 0,
            "errors": ["Sign in to sync medicine reminders."],
        }, status=401)
    result, status = sync_pending_medicines(request.user, request.POST.get("timezone", ""))
    return JsonResponse(result, status=status)


@login_required
@require_POST
def toggle_medicine(request):
    med_id = request.POST.get("med_id", "")
    med = get_object_or_404(MedicineSchedule, pk=med_id, user=request.user)
    med.taken = not med.taken
    med.status = "Taken" if med.taken else ("Synced" if med.synced_to_calendar else "Pending")
    med.save(update_fields=["taken", "status"])
    sync_medicine_event(request.user, med)
    messages.success(request, f"{med.name} marked as {med.status}.")
    return redirect("dashboard")


@login_required
@require_POST
def add_medicine(request):
    name = request.POST.get("name", "").strip()
    dose = request.POST.get("dose", "Daily Dose").strip() or "Daily Dose"
    time_label = request.POST.get("time_label", "08:00 AM").strip() or "08:00 AM"
    instructions = request.POST.get("instructions", "").strip()
    duration_raw = request.POST.get("duration_days", "7").strip()
    try:
        duration_days = max(1, min(90, int(duration_raw or "7")))
    except ValueError:
        duration_days = 7

    today = timezone.localdate()
    end_date = today + timezone.timedelta(days=duration_days - 1)

    if name:
        med, created = MedicineSchedule.objects.get_or_create(
            user=request.user,
            name=name[:150],
            time_label=time_label[:30],
            defaults={
                "dose": dose[:80],
                "instructions": instructions[:200],
                "start_date": today,
                "end_date": end_date,
                "status": "Pending",
                "taken": False,
                "is_active": True,
                "source": "manual",
                "sort_order": MedicineSchedule.objects.filter(user=request.user).count() + 1,
            },
        )
        if not created:
            med.dose = dose[:80]
            med.instructions = instructions[:200]
            med.start_date = today
            med.end_date = end_date
            med.is_active = True
            if not med.taken:
                med.status = "Pending"
            med.save(update_fields=["dose", "instructions", "start_date", "end_date", "is_active", "status"])
        synced = sync_medicine_event(request.user, med)
        if synced:
            if not med.taken:
                med.status = "Synced"
                med.save(update_fields=["status"])
            messages.success(request, f"Added {name} ({time_label}) and synced alarm to your Google Calendar.")
        elif has_google_calendar_tokens(request.user):
            messages.warning(request, f"Added {name} ({time_label}) to HealthMate, but Google Calendar sync failed. Try reconnecting Calendar.")
        else:
            messages.success(request, f"Added {name} ({time_label}) to your schedule. Connect Google Calendar to get native alarm notifications.")
    else:
        messages.error(request, "Please enter a medicine name.")
    return redirect("dashboard")


@login_required
@require_POST
def delete_medicine(request):
    med_id = request.POST.get("med_id", "")
    with transaction.atomic():
        med = get_object_or_404(MedicineSchedule.objects.select_for_update(), pk=med_id, user=request.user)
        med.delete()
    delete_medicine_event(request.user, med)
    messages.info(request, "Medicine removed from schedule.")
    return redirect("dashboard")


@login_required
@require_POST
def update_vitals(request):
    profile = provision_user_health_data(request.user)
    try:
        hr_raw = request.POST.get("heart_rate", "").strip()
        steps_raw = request.POST.get("steps", "").strip()
        goal_raw = request.POST.get("step_goal", "").strip()
        sleep_raw = request.POST.get("sleep_hours", "").strip()

        if hr_raw:
            profile.heart_rate = max(35, min(220, int(hr_raw)))
        if steps_raw:
            profile.steps = max(0, min(100000, int(steps_raw)))
        if goal_raw:
            profile.step_goal = max(1000, min(100000, int(goal_raw)))
        if sleep_raw:
            sleep_hours = float(sleep_raw)
            profile.sleep_minutes = max(60, min(960, round(sleep_hours * 60)))
            profile.sleep_score = min(99, max(45, round((profile.sleep_minutes / 480) * 90)))
        profile.save()
        messages.success(request, "Health metrics saved to your profile.")
    except (ValueError, TypeError):
        messages.error(request, "Please enter valid numeric values for your metrics.")
    return redirect("dashboard")


@login_required
@require_POST
def toggle_calendar(request):
    profile = provision_user_health_data(request.user)
    has_raw_tokens = bool(profile.google_access_token or profile.google_refresh_token)
    if not has_raw_tokens:
        if getattr(settings, "GOOGLE_CLIENT_ID", "").strip() and getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip():
            return redirect(f"{reverse('google_calendar_connect')}?next={reverse('dashboard')}")
        messages.error(request, "Google OAuth credentials are not configured in .env.")
        return redirect("dashboard")

    profile.google_calendar_connected = not profile.google_calendar_connected
    profile.save(update_fields=["google_calendar_connected"])
    if profile.google_calendar_connected:
        synced_appts, synced_meds = sync_user_pending_calendar_items(request.user)
        if synced_appts or synced_meds:
            messages.success(
                request,
                f"Google Calendar sync enabled! Synced {synced_meds} medicine alarm(s) and {synced_appts} appointment(s).",
            )
        else:
            messages.success(request, "Google Calendar sync is now active.")
    else:
        messages.info(request, "Google Calendar sync is now paused.")
    return redirect("dashboard")


@login_required
@require_POST
def mark_notifications_read(request):
    updated = Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    if updated:
        messages.success(request, f"Marked {updated} notification(s) as read.")
    else:
        messages.info(request, "All notifications are already read.")
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or reverse("dashboard")
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = reverse("dashboard")
    return redirect(next_url)


@guest_preview
@login_required
def dr_booking(request):
    ensure_doctors_seeded()

    if request.method == "POST":
        doctor_slug = request.POST.get("doctor_id", "").strip()
        date_raw = request.POST.get("date", "").strip()
        time_raw = request.POST.get("time", "").strip()
        visit_type = request.POST.get("visit_type", Appointment.VISIT_VIDEO).strip()

        if visit_type not in (Appointment.VISIT_VIDEO, Appointment.VISIT_CLINIC):
            visit_type = Appointment.VISIT_VIDEO

        if doctor_slug:
            doctor = Doctor.objects.filter(slug=doctor_slug).first()
        else:
            doctor = Doctor.objects.first()
        if not doctor:
            messages.error(request, "Selected doctor was not found.")
            return redirect("dr_booking")

        today = timezone.localdate()
        try:
            parsed_date = datetime.strptime(date_raw, "%Y-%m-%d").date() if date_raw else (today + timezone.timedelta(days=1))
        except ValueError:
            messages.error(request, "Please select a valid appointment date.")
            return redirect("dr_booking")

        if parsed_date < today:
            messages.error(request, "Appointment date cannot be in the past.")
            return redirect("dr_booking")

        try:
            parsed_time = datetime.strptime(time_raw, "%H:%M").time() if time_raw else time(10, 30)
        except ValueError:
            messages.error(request, "Please select a valid appointment time.")
            return redirect("dr_booking")

        if parsed_date == today and parsed_time < timezone.localtime().time():
            messages.error(request, "Appointment time cannot be in the past.")
            return redirect("dr_booking")

        reason = request.POST.get("reason", "").strip()[:255]

        with transaction.atomic():
            doctor = Doctor.objects.select_for_update().get(pk=doctor.pk)
            conflict_exists = (
                Appointment.objects.select_for_update()
                .filter(
                    doctor=doctor,
                    appointment_date=parsed_date,
                    appointment_time=parsed_time,
                )
                .exclude(status=Appointment.STATUS_CANCELLED)
                .exists()
            )
            if conflict_exists:
                messages.error(
                    request,
                    f"{doctor.name} is already booked on {parsed_date.strftime('%d %b %Y')} at {parsed_time.strftime('%I:%M %p')}. "
                    "Please choose a different time slot or doctor.",
                )
                return redirect("dr_booking")

            appt = Appointment.objects.create(
                user=request.user,
                doctor=doctor,
                appointment_date=parsed_date,
                appointment_time=parsed_time,
                visit_type=visit_type,
                status=Appointment.STATUS_SCHEDULED,
                fee_inr=doctor.fee_inr,
                reason=reason,
                meeting_id="HM-PENDING",
            )
            appt.meeting_id = f"HM-{doctor.location[:5].upper()}-{1000 + appt.id}"
            appt.save(update_fields=["meeting_id"])

        cal_synced = sync_appointment_event(request.user, appt)

        Notification.objects.create(
            user=request.user,
            title="Appointment Confirmed",
            message=f"{doctor.name} • {appt.date_display} at {appt.time_display}",
            category="appointment",
        )

        cal_note = " & added to your Google Calendar" if cal_synced else ""
        messages.success(
            request,
            f"Appointment confirmed with {doctor.name} on {appt.date_display} at {appt.time_display} (Fee: ₹{doctor.fee_inr}){cal_note}.",
        )
        return redirect("dr_booking")

    selected_doctor = None
    selected_slug = request.GET.get("doctor_id", "").strip()
    if selected_slug:
        selected_doctor = Doctor.objects.filter(slug=selected_slug, status=Doctor.STATUS_AVAILABLE).first()
        if not selected_doctor:
            messages.warning(request, "That doctor is no longer available. Please choose another doctor.")
    q = request.GET.get("q", "").strip()
    specialty = request.GET.get("specialty", "").strip()
    location = request.GET.get("location", "").strip()
    if specialty in {"All", "All Specialities"}:
        specialty = ""
    if location == "Any Location":
        location = ""

    qs = Doctor.objects.all()

    if q:
        qs = qs.filter(
            Q(name__icontains=q) | Q(specialty__icontains=q) | Q(hospital__icontains=q)
        )
    if specialty:
        qs = qs.filter(specialty=specialty)
    if location:
        qs = qs.filter(location=location)

    locations = Doctor.objects.order_by("location").values_list("location", flat=True).distinct()
    icons = {spec["name"]: spec["icon"] for spec in SPECIALTIES}
    specialties = Doctor.objects.order_by("specialty").values_list("specialty", flat=True).distinct()
    upcoming_bookings = list(upcoming_appointments(request.user))
    booking = upcoming_bookings[0] if upcoming_bookings else None
    unfiltered = not (q or specialty or location)
    show_all = unfiltered and request.GET.get("view") == "all"

    context = {
        "active_page": "dr_booking",
        "selected_doctor": selected_doctor,
        "doctors": list(qs),
        "specialties": [{"name": name, "icon": icons.get(name, "stethoscope")} for name in specialties],
        "locations": locations,
        "selected_specialty": specialty,
        "selected_location": location,
        "search_query": q,
        "show_all": show_all,
        "preview_doctors": unfiltered and not show_all,
        "booking": booking,
        "upcoming_bookings": upcoming_bookings,
        "default_date": (timezone.localdate() + timezone.timedelta(days=1)).strftime("%Y-%m-%d"),
    }
    return render(request, "healthmeate/dr_booking.html", context)


@login_required
@require_POST
def cancel_booking(request):
    appt_id = request.POST.get("appointment_id", "").strip()
    with transaction.atomic():
        bookings = upcoming_appointments(request.user).select_for_update()
        appt = get_object_or_404(bookings, pk=appt_id) if appt_id else bookings.first()
        if appt:
            appt.status = Appointment.STATUS_CANCELLED
            appt.save(update_fields=["status"])
            Notification.objects.create(
                user=request.user,
                title="Appointment Cancelled",
                message=f"Cancelled {appt.doctor.name} on {appt.date_display}",
                category="appointment",
            )
    if appt:
        delete_appointment_event(request.user, appt)
        messages.info(request, f"Your appointment with {appt.doctor.name} has been cancelled.")
    else:
        messages.warning(request, "No active appointment found to cancel.")
    return redirect("dr_booking")


@login_required
def appointment_ics(request, appointment_id):
    appt = get_object_or_404(Appointment, pk=appointment_id, user=request.user)
    start_dt = datetime.combine(appt.appointment_date, appt.appointment_time)
    end_dt = start_dt + timezone.timedelta(minutes=45)
    ics_content = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//HealthMate//Appointment//EN",
            "BEGIN:VEVENT",
            f"UID:healthmate-appt-{appt.id}@healthmate.local",
            f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M00')}",
            f"DTEND:{end_dt.strftime('%Y%m%dT%H%M00')}",
            f"SUMMARY:HealthMate {appt.visit_type} - {appt.doctor.name}",
            f"LOCATION:{appt.doctor.hospital}",
            f"DESCRIPTION:Doctor: {appt.doctor.name} ({appt.doctor.specialty}) | Fee: INR {appt.fee_inr} | Meeting ID: {appt.meeting_id}",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    response = HttpResponse(ics_content, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="appointment_{appt.id}.ics"'
    return response


def _get_session_chat_history(request) -> list:
    history = request.session.get("bot_chat_history")
    if not isinstance(history, list) or not history:
        history = [build_welcome_chat_message()]
        request.session["bot_chat_history"] = history
    return history


def _next_session_msg_id(history: list) -> int:
    if not history:
        return 1
    return max(int(item.get("id", 0)) for item in history) + 1


def _parse_iso_date(value: str):
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


@transaction.atomic
def _save_prescription(user, items):
    """Save the whole course or none, serializing duplicate imports per user."""
    validate_prescription_schedule(items)
    User.objects.select_for_update().get(pk=user.pk)
    existing = list(MedicineSchedule.objects.filter(user=user))
    reminders = []
    for entry in items:
        clock = entry["time_label"]
        start = date.fromisoformat(entry["start_date"])
        end = date.fromisoformat(entry["end_date"])
        matches = [
            med for med in existing
            if med.name.casefold() == entry["name"].casefold()
            and (not med.end_date or med.end_date >= start)
            and (not med.start_date or med.start_date <= end)
        ]
        med = next((m for m in matches if prescription_time(m.time_label) == clock), None)
        if matches and not (
            med and med.is_active and med.source == "prescription"
            and med.uses_default_time == entry.get("uses_default_time", False)
            and med.dose == entry["dose"] and med.instructions == entry["instructions"]
            and med.start_date == start and med.end_date == end
        ):
            raise ValidationError("This medicine overlaps an existing reminder. Check your dashboard before adding it.")
        if not med:
            med = MedicineSchedule.objects.create(
                user=user, name=entry["name"], time_label=clock, dose=entry["dose"],
                instructions=entry["instructions"], start_date=start, end_date=end,
                time_zone=entry["timezone"], uses_default_time=entry.get("uses_default_time", False),
                source="prescription", is_active=True, status="Pending",
                sort_order=len(existing) + len(reminders) + 1,
            )
        reminders.append(med)
    return reminders


def _stage_prescription(request, history, message, items):
    """Issue a fresh confirmation token for exactly the schedule displayed."""
    validate_prescription_schedule(items)
    pending = request.session.get("pending_prescription_reminders") or {}
    previous_id = pending.get("message_id")
    if previous_id and previous_id != message["id"]:
        for row in history:
            if row["id"] == previous_id and row.get("msg_type") == "extracted_schedule":
                row["payload_json"]["status"] = "cancelled"
                row["payload_json"].pop("preview_id", None)
                row.pop("manual", None)
                break
    message.pop("manual", None)
    message.update(msg_type="extracted_schedule", payload_json={
        "source_file": message["file_name"], "items": items, "synced": False,
        "status": "pending", "preview_id": secrets.token_urlsafe(24),
    })
    request.session["pending_prescription_reminders"] = {
        "message_id": message["id"], "source_file": message["file_name"], "items": items,
    }
    request.session["bot_chat_history"] = history
    return previous_id


def _posted_prescription_preview(request, chat_history):
    msg_id = request.POST.get("message_id", "")
    preview_id = request.POST.get("preview_id", "")
    pending = request.session.get("pending_prescription_reminders") or {}
    target_id = str(pending.get("message_id", ""))
    rx_msg = next((m for m in chat_history if m.get("msg_type") == "extracted_schedule"
                   and str(m["id"]) == target_id), None)
    if (not rx_msg or msg_id != target_id or not preview_id
            or preview_id != rx_msg["payload_json"].get("preview_id")):
        messages.error(request, "Select the latest pending prescription.")
        return

    payload = rx_msg["payload_json"]
    items = pending.get("items")
    if payload.get("status") != "pending" or not items or items != payload.get("items"):
        messages.error(request, "Review the latest prescription before confirming.")
        return
    return rx_msg


def _confirm_pending_prescription_reminders(request, chat_history):
    rx_msg = _posted_prescription_preview(request, chat_history)
    if not rx_msg or rx_msg.get("manual", {}).get("requested"):
        return
    payload = rx_msg["payload_json"]
    try:
        _activate_prescription(request, chat_history, rx_msg, payload["items"])
    except ValidationError as exc:
        payload["warning"] = exc.messages[0]
        chat_history.append({
            "id": _next_session_msg_id(chat_history), "role": "assistant",
            "msg_type": "text", "text": payload["warning"], "time_label": _format_human_time(),
        })
        request.session["bot_chat_history"] = chat_history
        return


def _activate_prescription(request, chat_history, rx_msg, items):
    """Shared commit point for reviewed Gemini schedules and manual submissions."""
    reminders = _save_prescription(request.user, items)
    rx_msg.pop("manual", None)
    can_sync = has_google_calendar_tokens(request.user)
    synced = 0
    calendar_issues = []
    synced_names = []
    unsynced_names = []
    updated_items = []
    for item, med in zip(items, reminders):
        if med.synced_to_calendar:
            synced += 1
        elif can_sync and not calendar_issues and sync_medicine_event(
            request.user,
            med,
            time_zone=item.get("timezone", settings.TIME_ZONE),
            duration_days=item["duration_days"],
            issues=calendar_issues,
        ):
            if not med.taken:
                med.status = "Synced"
                med.save(update_fields=["status"])
            synced += 1
        (synced_names if med.synced_to_calendar else unsynced_names).append(f"{med.name} ({med.time_label})")
        updated_items.append({
            **item,
            "med_id": med.id,
            "synced_to_calendar": med.synced_to_calendar,
        })

    rx_msg.update(msg_type="extracted_schedule", payload_json={
        "source_file": rx_msg["file_name"],
        "items": updated_items,
        "med_ids": [med.id for med in reminders],
    })
    payload = rx_msg["payload_json"]
    total = len(reminders)
    payload.update(
        status="confirmed",
        synced=synced == total,
        synced_count=synced,
        calendar_issue=calendar_issues[0] if calendar_issues else "",
        reconnect_calendar=CALENDAR_RECONNECT in calendar_issues,
        has_calendar_tokens=can_sync,
        can_retry=can_sync and synced < total,
    )
    pending = request.session.get("pending_prescription_reminders") or {}
    if pending.get("message_id") == rx_msg["id"]:
        request.session.pop("pending_prescription_reminders", None)
    summary = f"{total} active medicine reminder(s) saved. "
    if can_sync:
        summary += f"Google Calendar synced {synced} of {total}."
        if synced < total:
            if synced_names:
                summary += f" Synced: {', '.join(synced_names)}."
            if unsynced_names:
                summary += f" Pending retry: {', '.join(unsynced_names)}."
            summary += " Your local reminders are saved. " + (
                calendar_issues[0] if calendar_issues else "Select Retry Calendar Sync to try again."
            )
    else:
        summary += "Connect Google Calendar, then click Sync to Calendar on the saved schedule."
    Notification.objects.create(user=request.user, title="Prescription Saved", message=summary, category="medicine")
    chat_history.append({
        "id": _next_session_msg_id(chat_history), "role": "assistant",
        "msg_type": "prescription_confirmed" if synced == total else "calendar_connect_prompt",
        "text": summary, "time_label": _format_human_time(),
        "payload_json": {
            "added_count": total,
            "synced_count": synced,
            "needs_calendar_connect": not can_sync,
            "can_retry": can_sync and synced < total,
            "rx_message_id": rx_msg["id"],
        },
    })
    request.session["bot_chat_history"] = chat_history


def _cancel_pending_prescription_reminders(request, chat_history: list, msg_id: str = "") -> None:
    """Discard pending prescription reminders without saving anything to DB or Calendar."""
    pending = request.session.get("pending_prescription_reminders")
    if not pending or (msg_id and msg_id != str(pending["message_id"])):
        return
    request.session.pop("pending_prescription_reminders")
    target_id = msg_id or (str(pending.get("message_id")) if isinstance(pending, dict) and pending.get("message_id") else "")
    for item in reversed(chat_history):
        if item.get("msg_type") == "extracted_schedule":
            if not target_id or str(item.get("id")) == target_id:
                payload = dict(item.get("payload_json") or {})
                item.pop("manual", None)
                payload["status"] = "cancelled"
                item["payload_json"] = payload
                break

    chat_history.append(
        {
            "id": _next_session_msg_id(chat_history),
            "role": "assistant",
            "msg_type": "text",
            "text": "Cancelled — no prescription reminders were saved or synced. You can upload another prescription or pick an option below.",
            "time_label": _format_human_time(),
        }
    )
    request.session["bot_chat_history"] = chat_history
    messages.info(request, "Pending prescription reminders cancelled.")


def _compress_uploaded_image(uploaded_file, max_dim: int = 1600):
    """Downscale and compress uploaded raster images with Pillow while preserving non-image or tiny inputs."""
    from io import BytesIO
    from django.core.files.base import ContentFile

    ext = Path(uploaded_file.name).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        return uploaded_file
    try:
        from PIL import Image, ImageOps

        uploaded_file.seek(0)
        with Image.open(uploaded_file) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            out = BytesIO()
            fmt = "PNG" if ext == ".png" else ("WEBP" if ext == ".webp" else "JPEG")
            if fmt == "JPEG" and im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGB")
            save_kwargs = {"optimize": True}
            if fmt in ("JPEG", "WEBP"):
                save_kwargs["quality"] = 82
            im.save(out, format=fmt, **save_kwargs)
            compressed = ContentFile(out.getvalue(), name=uploaded_file.name)
            return compressed if compressed.size < uploaded_file.size else uploaded_file
    except Exception:
        try:
            uploaded_file.seek(0)
        except Exception:
            pass
        return uploaded_file


@login_required
@never_cache
@require_POST
def parse_prescription(request):
    """Create an editable session preview without activating reminders."""
    uploaded_file = request.FILES.get("prescription_file")
    if not uploaded_file or set(request.FILES) != {"prescription_file"}:
        return JsonResponse({"error": "Attach one prescription image or PDF."}, status=400)
    file_ext = Path(uploaded_file.name).suffix.lower()
    error = None
    if len(request.FILES.getlist("prescription_file")) != 1:
        error = "Attach one prescription at a time."
    elif file_ext not in _PRESCRIPTION_EXTENSIONS:
        error = "Please upload a PNG, JPG, JPEG, WEBP image or PDF prescription."
    elif not uploaded_file.size:
        error = "This file is empty. Choose an image or PDF."
    elif uploaded_file.size > 10 * 1024 * 1024:
        error = "Prescription file is too large (max 10 MB)."
    if error:
        return JsonResponse({"error": error}, status=400)

    chat_history = list(_get_session_chat_history(request))
    first_new = len(chat_history)
    refresh_ids = set()
    prompt = request.POST.get("prompt", "").strip()
    now_label = _format_human_time()
    fs = _prescription_storage(request.user.id)
    try:
        file_to_save = _compress_uploaded_image(uploaded_file, max_dim=1600)
        saved_name = fs.save(secrets.token_hex(16) + file_ext, file_to_save)
    except OSError:
        error = "The upload could not be stored. Please try again."
        return JsonResponse({"error": error}, status=503)
    request.session["bot_started"] = True
    file_url = fs.url(saved_name)
    saved_path = Path(fs.path(saved_name))
    saved_size = getattr(file_to_save, "size", uploaded_file.size)
    size_mb = round(saved_size / (1024 * 1024), 2)
    size_label = f"{size_mb} MB" if size_mb >= 0.1 else f"{max(1, saved_size // 1024)} KB"
    is_image = file_ext in {".png", ".jpg", ".jpeg", ".webp"}

    chat_history.append(
        {
            "id": _next_session_msg_id(chat_history),
            "role": "user",
            "msg_type": "prescription_upload",
            "file_name": uploaded_file.name,
            "file_size": size_label,
            "file_url": file_url,
            "is_image": is_image,
            "text": prompt or "Please show me the prescription schedule for review.",
            "time_label": now_label,
        }
    )

    scan_error = (
        "We're sorry — we couldn't read your prescription automatically. "
        "Please double-check the image quality or enter your medicine details below "
        "so we can set up your reminders."
    )
    try:
        extracted_items, excluded = extract_prescription_items(saved_path)
    except VisionUnavailable:
        extracted_items, excluded = [], []
        scan_error = (
            "I'm sorry, I ran into a technical hiccup while reading that prescription. "
            "Automatic scanning is unavailable. Try again later or enter the details manually below."
        )
    # A newer upload invalidates earlier manual submit buttons.
    for row in chat_history[:first_new]:
        if row.pop("manual", None):
            refresh_ids.add(row["id"])
    rx_msg_id = _next_session_msg_id(chat_history)
    if not extracted_items:
        chat_history.append({
            "id": rx_msg_id,
            "role": "assistant",
            "msg_type": "text",
            "text": scan_error,
            "file_name": uploaded_file.name,
            "time_label": _format_human_time(),
        })
    else:
        rx_msg = {
            "id": rx_msg_id, "role": "assistant", "file_name": uploaded_file.name,
            "time_label": _format_human_time(),
        }
        chat_history.append(rx_msg)
        previous_id = _stage_prescription(request, chat_history, rx_msg, extracted_items)
        if previous_id:
            refresh_ids.add(previous_id)
    # A normalized schedule is reviewable even if it includes suggested times.
    manual_required = not extracted_items
    chat_history[-1]["excluded_prn"] = excluded
    if manual_required:
        chat_history[-1]["manual"] = {
            "token": secrets.token_urlsafe(24), "rows": manual_schedule_rows([]),
        }
    request.session["bot_chat_history"] = chat_history
    request.session["bot_state"] = {"topic": None, "step": 0, "data": {}}
    rows = [m for m in chat_history[:first_new] if m["id"] in refresh_ids] + chat_history[first_new:]
    return JsonResponse({
        "message_id": rx_msg_id,
        "status": "pending" if extracted_items else "failed",
        "auto_confirmed": False,
        "schedule": extracted_items,
        "excluded_prn": excluded,
        "manual_required": manual_required,
        "error": None if extracted_items else scan_error,
        "html": render_to_string("healthmeate/chat_messages.html", {"chat_history": rows}, request=request),
    })


@guest_preview
@login_required
@never_cache
def ai_bot(request):
    if request.FILES:
        return JsonResponse({"error": "Upload files using the prescription scanner."}, status=400)
    provision_user_health_data(request.user)
    chat_history = list(_get_session_chat_history(request))

    if request.method == "POST":
        ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        selected = [normalize_symptom(name) for name in request.POST.getlist("symptoms")]
        if any(value not in RULES for value in selected):
            return JsonResponse({"error": "Choose a listed symptom."}, status=400)
        first_new = len(chat_history)
        refresh_id = None
        request.session["bot_started"] = True
        prompt = request.POST.get("prompt", "").strip()
        if selected:
            names = ", ".join(dict.fromkeys(selected))
            prompt = f"{names}\n{prompt}" if prompt else names
        now_label = _format_human_time()

        if prompt:
            if prompt.casefold() in {"start over", "new chat", "reset chat"}:
                _clear_bot_session(request, user=request.user)
                request.session["bot_started"] = True
                _get_session_chat_history(request)
                if ajax:
                    return HttpResponse(status=204)
                return redirect("ai_bot")
            chat_history.append(
                {
                    "id": _next_session_msg_id(chat_history),
                    "role": "user",
                    "msg_type": "text",
                    "text": prompt,
                    "time_label": now_label,
                }
            )
            lowered_prompt = prompt.lower().strip()
            pending = request.session.get("pending_prescription_reminders")
            cancel_words = {"no", "n", "cancel", "discard", "stop"}
            topic = (request.session.get("bot_state") or {}).get("topic")
            if pending and lowered_prompt in {"yes", "confirm", "confirm reminders", "confirm & set reminders"} and topic in (None, "prescription"):
                chat_history.append({
                    "id": _next_session_msg_id(chat_history), "role": "assistant",
                    "msg_type": "text", "time_label": now_label,
                    "text": "Review your prescription preview and click Confirm to save reminders. "
                            "Use Edit Details first if anything is missing.",
                })
                request.session["bot_chat_history"] = chat_history
            elif pending and (not topic or topic == "prescription") and lowered_prompt in cancel_words:
                refresh_id = pending.get("message_id")
                _cancel_pending_prescription_reminders(request, chat_history)
            else:
                current_state = request.session.get("bot_state") or {"topic": None, "step": 0, "data": {}}
                if selected:
                    current_state = {"topic": "assessment"}
                reply, updated_state = generate_health_reply(
                    prompt, user=request.user, state=current_state, chat_history=chat_history[:first_new]
                )
                assessment = updated_state.pop("assessment", None)
                choices = updated_state.pop("choices", None)
                request.session["bot_state"] = updated_state
                # Only conversational turns may be reused in the model prompt.
                conversational = updated_state.get("topic") not in {"appointment", "schedule", "reminders", "doctors", "reports"}
                chat_history[-1]["conversational"] = conversational
                chat_history.append(
                    {
                        "id": _next_session_msg_id(chat_history),
                        "role": "assistant",
                        "msg_type": "text",
                        "text": reply,
                        "conversational": conversational,
                        "suggestions": updated_state.get("suggestions", []),
                        "assessment": assessment,
                        "choices": choices,
                        "time_label": _format_human_time(),
                    }
                )
                request.session["bot_chat_history"] = chat_history
        else:
            messages.warning(request, "Please type a health question or attach a prescription image.")

        last = chat_history[-1]
        if (last.get("assessment") or last.get("choices")) and (
            ajax or selected or request.headers.get("Accept") == "application/json"
        ):
            return JsonResponse({
                "reply": last["text"],
                "choices": last.get("choices") or [],
                **(last.get("assessment") or {}),
                "html": render_to_string("healthmeate/chat_messages.html", {
                    "chat_history": chat_history[first_new:],
                }, request=request),
            })
        if ajax:
            # Refresh prescription cards whose confirmation state changed, never replay old answers.
            rows = chat_history[first_new:]
            if refresh_id:
                rows = [m for m in chat_history[:first_new] if m.get("id") == refresh_id] + rows
            return render(request, "healthmeate/chat_messages.html", {"chat_history": rows})
        return redirect("ai_bot")

    bot_started = bool(request.session.get("bot_started", False))
    rx_msgs = [m for m in chat_history if m.get("msg_type") == "extracted_schedule"]
    latest_rx = rx_msgs[-1] if rx_msgs else None
    calendar_synced = bool(latest_rx and (latest_rx.get("payload_json") or {}).get("synced"))

    context = {
        "active_page": "ai_bot",
        "groq_configured": bool(settings.GROQ_API_KEY),
        "gemini_configured": bool(settings.GEMINI_API_KEY),
        "vision_configured": bool(settings.GOOGLE_VISION_API_KEY),
        "reminder_timezone": settings.TIME_ZONE,
        "bot_started": bot_started,
        "chat_history": chat_history,
        "calendar_synced": calendar_synced,
    }
    return render(request, "healthmeate/ai_bot.html", context)


@login_required
@require_POST
def start_bot(request):
    _clear_bot_session(request, user=request.user)
    request.session["bot_started"] = True
    _get_session_chat_history(request)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return HttpResponse('{"ok": true}', content_type="application/json")
    return redirect("ai_bot")


@login_required
@require_POST
def prescription_entry_mode(request):
    """Switch between the current review and an explicitly requested manual editor."""
    history = list(_get_session_chat_history(request))
    message = _posted_prescription_preview(request, history)
    if not message:
        return redirect("ai_bot")
    payload = message["payload_json"]
    mode = request.POST.get("mode")
    if mode not in {"manual", "review"}:
        return JsonResponse({"error": "Choose manual entry or review."}, status=400)
    if mode == "manual":
        message["manual"] = {
            "requested": True, "token": secrets.token_urlsafe(24),
            "rows": manual_schedule_rows(payload["items"]),
        }
    else:
        message.pop("manual", None)
    # A Confirm button in a different tab must not approve the previous state.
    payload["preview_id"] = secrets.token_urlsafe(24)
    request.session["bot_chat_history"] = history
    return redirect(f"{reverse('ai_bot')}#rx-message-{message['id']}")


@login_required
@require_POST
def confirm_manual_prescription(request):
    history = list(_get_session_chat_history(request))
    message = next((row for row in history if str(row["id"]) == request.POST.get("message_id")), None)
    if (not message or not message.get("manual")
            or (message.get("msg_type") == "extracted_schedule" and not message["manual"].get("requested"))
            or request.POST.get("manual_token") != message["manual"]["token"]):
        return JsonResponse({"error": "This form has expired. Review your latest upload."}, status=409)
    items = manual_schedule_items(request.POST)
    if not items:
        return JsonResponse({"error": (
            "Please enter a valid medicine name, dosage strength and form, schedule preset, "
            "distinct reminder time(s), start date, and treatment duration (minimum 1 day, max 90 days)."
        )}, status=400)
    try:
        _stage_prescription(request, history, message, items)
    except ValidationError as exc:
        return JsonResponse({"error": exc.messages[0]}, status=400)
    return JsonResponse({"redirect": reverse("ai_bot")})


@login_required
@require_POST
def sync_prescription_calendar(request):
    chat_history = list(_get_session_chat_history(request))
    _confirm_pending_prescription_reminders(request, chat_history)
    return redirect("ai_bot")


@login_required
@require_POST
def retry_prescription_sync(request):
    """Retry Google Calendar sync for confirmed reminders that failed or missed sync."""
    msg_id = request.POST.get("message_id", "").strip()
    chat_history = list(_get_session_chat_history(request))
    rx_msg = next(
        (
            item
            for item in chat_history
            if item.get("msg_type") == "extracted_schedule" and str(item.get("id")) == msg_id
        ),
        None,
    )
    if not rx_msg or (rx_msg.get("payload_json") or {}).get("status") != "confirmed":
        messages.error(request, "No confirmed prescription schedule found to retry.")
        return redirect("ai_bot")

    if not has_google_calendar_tokens(request.user):
        messages.info(request, "Connect Google Calendar to sync your saved reminders.")
        return redirect("ai_bot")

    payload = dict(rx_msg.get("payload_json") or {})
    try:
        validate_prescription_schedule(payload.get("items"))
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect("ai_bot")
    med_ids = payload.get("med_ids") or []
    meds_by_id = {
        med.id: med
        for med in MedicineSchedule.objects.filter(user=request.user, pk__in=med_ids, is_active=True)
    }
    synced = 0
    calendar_issues = []
    synced_names = []
    unsynced_names = []
    updated_items = []
    for item in payload.get("items", []):
        med = meds_by_id.get(item.get("med_id"))
        if med:
            if not med.synced_to_calendar and not calendar_issues and sync_medicine_event(
                request.user,
                med,
                time_zone=item.get("timezone", settings.TIME_ZONE),
                duration_days=item["duration_days"],
                issues=calendar_issues,
            ):
                if not med.taken:
                    med.status = "Synced"
                    med.save(update_fields=["status"])
            is_synced = med.synced_to_calendar
            if is_synced:
                synced += 1
                synced_names.append(f"{med.name} ({med.time_label})")
            else:
                unsynced_names.append(f"{med.name} ({med.time_label})")
            updated_items.append({**item, "synced_to_calendar": is_synced})
        else:
            if item.get("synced_to_calendar"):
                synced += 1
            updated_items.append(item)

    total = len(updated_items)
    payload.update(
        items=updated_items,
        synced=total > 0 and synced == total,
        synced_count=synced,
        calendar_issue=calendar_issues[0] if calendar_issues else "",
        reconnect_calendar=CALENDAR_RECONNECT in calendar_issues,
        has_calendar_tokens=True,
        can_retry=synced < total,
    )
    rx_msg["payload_json"] = payload
    if synced == total:
        summary = f"All {total} medicine reminder(s) are now synced to Google Calendar."
    else:
        summary = (
            f"Google Calendar synced {synced} of {total} reminder(s). "
            + (f"Synced: {', '.join(synced_names)}. " if synced_names else "")
            + (f"Still pending retry: {', '.join(unsynced_names)}." if unsynced_names else "")
        )
    chat_history.append({
        "id": _next_session_msg_id(chat_history),
        "role": "assistant",
        "msg_type": "prescription_confirmed" if synced == total else "text",
        "text": summary,
        "time_label": _format_human_time(),
    })
    request.session["bot_chat_history"] = chat_history
    return redirect("ai_bot")


@login_required
@require_POST
def cancel_prescription_reminders(request):
    msg_id = request.POST.get("message_id", "").strip()
    chat_history = list(_get_session_chat_history(request))
    _cancel_pending_prescription_reminders(request, chat_history, msg_id=msg_id)
    return redirect("ai_bot")


@login_required
@require_POST
def edit_prescription(request):
    msg_id = request.POST.get("message_id", "").strip()
    chat_history = list(_get_session_chat_history(request))
    rx_msg = next(
        (
            item
            for item in chat_history
            if item.get("msg_type") == "extracted_schedule" and str(item.get("id")) == msg_id
        ),
        None,
    )
    pending = request.session.get("pending_prescription_reminders") or {}
    if rx_msg is None or str(pending.get("message_id")) != msg_id:
        messages.error(request, "This preview is no longer active. Review the latest upload.")
        return redirect("ai_bot")

    names = request.POST.getlist("med_name")
    doses = request.POST.getlist("med_dose")
    times = request.POST.getlist("med_time")
    instructions_list = request.POST.getlist("med_instructions")
    durations_list = request.POST.getlist("med_duration")
    starts = request.POST.getlist("med_start")

    prev_items = list((rx_msg.get("payload_json") or {}).get("items", []))
    if (len(names) != len(prev_items) or len(doses) != len(names) or len(times) != len(names)
            or (starts and len(starts) != len(names)) or (durations_list and len(durations_list) != len(names))):
        messages.error(request, "Complete every reminder in the schedule.")
        return redirect("ai_bot")
    updated_items = []
    seen = set()
    for i, prev in enumerate(prev_items):
        name, dose = names[i].strip(), doses[i].strip()
        clock = prescription_time(times[i])
        instr = instructions_list[i].strip() if i < len(instructions_list) else ""
        raw_days = durations_list[i] if i < len(durations_list) else str(prev["duration_days"])
        key = (name.casefold(), clock)
        if (not 1 <= len(name) <= 150 or not 1 <= len(dose) <= 80 or len(instr) > 200
                or not clock or key in seen or not re.fullmatch(r"[1-9][0-9]?", raw_days) or int(raw_days) > 90):
            messages.error(request, "Enter each medicine, dose, distinct clock time and duration (1–90 days).")
            return redirect("ai_bot")
        seen.add(key)
        days = int(raw_days)
        start = _parse_iso_date(starts[i] if starts else prev["start_date"])
        if not start or start > date.max - timedelta(days=days - 1):
            messages.error(request, "Enter a valid start date for each reminder.")
            return redirect("ai_bot")
        end = start + timedelta(days=days - 1)
        if end < timezone.localdate():
            messages.error(request, "This course has already ended. Check the dates before continuing.")
            return redirect("ai_bot")
        hhmm = datetime.strptime(clock, "%I:%M %p").strftime("%H:%M")
        updated_items.append({
            **prev, "name": name, "dose": dose, "dosage": dose, "time_label": clock, "timing": hhmm,
            "uses_default_time": prev.get("uses_default_time", False) and clock == prev["time_label"],
            "duration_days": days, "start_date": start.isoformat(), "end_date": end.isoformat(),
            "instructions": instr, "unclear": False, "unclear_note": "",
            "details": " • ".join(filter(None, (dose, prev.get("frequency"), instr, clock, f"{days} days"))),
        })

    if updated_items:
        timings_by_name = {}
        for item in updated_items:
            timings_by_name.setdefault(item["name"].casefold(), []).append(item["timing"])
        for item in updated_items:
            item["timings"] = list(timings_by_name[item["name"].casefold()])
            item["frequency_per_day"] = len(item["timings"])
        try:
            _stage_prescription(request, chat_history, rx_msg, updated_items)
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
            return redirect("ai_bot")
        messages.success(request, "Prescription schedule details updated. Click Confirm to save.")
    else:
        messages.error(request, "Please provide at least one medicine name.")
    return redirect("ai_bot")


@login_required
@require_POST
def reset_chat(request):
    _clear_bot_session(request, user=request.user)
    if request.session.get(f"bot_cleanup_{request.user.id}"):
        messages.warning(request, "Chat cleared. Some uploads could not be removed. Reset again to retry.")
    else:
        messages.info(request, "AI Health Bot conversation reset.")
    return redirect("ai_bot")


@guest_preview
@login_required
def workout_plans(request):
    provision_user_health_data(request.user)
    category = request.GET.get("category", "All Routines").strip() or "All Routines"
    categories = ["All Routines", "Cardio", "Strength", "Walking", "Mindfulness", "Custom"]

    routines_qs = WorkoutRoutine.objects.filter(user=request.user)
    if category != "All Routines":
        routines_qs = routines_qs.filter(category=category)

    stats = compute_weekly_stats(request.user)

    context = {
        "active_page": "workout_plans",
        "categories": categories,
        "selected_category": category,
        "routines": list(routines_qs),
        "weekly_activity": stats["weekly_activity"],
        "total_minutes": stats["total_minutes"],
        "goal_minutes": stats["goal_minutes"],
        "goal_percent": stats["goal_percent"],
        "days_completed": stats["days_completed"],
        "streak_days": stats["streak_days"],
    }
    return render(request, "healthmeate/workout_plans.html", context)


@login_required
@require_POST
def toggle_workout(request):
    routine_id = request.POST.get("routine_id", "")
    category = request.POST.get("category", "").strip()
    routine = get_object_or_404(WorkoutRoutine, pk=routine_id, user=request.user)
    routine.completed = not routine.completed
    routine.completed_at = timezone.localtime().strftime("%I:%M %p") if routine.completed else "Pending"
    routine.save(update_fields=["completed", "completed_at"])

    sync_today_workout_log(request.user)
    messages.success(
        request,
        f"Completed '{routine.title}'!" if routine.completed else f"Marked '{routine.title}' as pending.",
    )

    if category and category != "All Routines":
        return redirect(f"{reverse('workout_plans')}?{urlencode({'category': category})}")
    return redirect("workout_plans")


@login_required
@require_POST
def add_custom_workout(request):
    title = request.POST.get("title", "").strip()
    duration = request.POST.get("duration_min", "20").strip()
    category = request.POST.get("category", "Custom").strip() or "Custom"
    description = request.POST.get("description", "").strip()

    if category not in {"Cardio", "Strength", "Walking", "Mindfulness", "Custom"}:
        category = "Custom"

    illustration_map = {
        "Cardio": "cardio",
        "Strength": "strength",
        "Walking": "walking",
        "Mindfulness": "mindfulness",
        "Custom": "strength",
    }

    if title:
        try:
            dur_val = max(5, min(180, int(duration)))
        except ValueError:
            dur_val = 20
        slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:45] or "custom"
        WorkoutRoutine.objects.create(
            user=request.user,
            slug=f"{slug}_{WorkoutRoutine.objects.filter(user=request.user).count() + 1}",
            title=title,
            category=category,
            duration_min=dur_val,
            intensity="Custom Routine",
            calories=dur_val * 6,
            illustration=illustration_map.get(category, "strength"),
            description=description or "Personalized fitness routine.",
            completed=False,
            completed_at="Pending",
        )
        messages.success(request, f"Added routine: {title}")
    else:
        messages.error(request, "Please enter a routine name.")
    return redirect(f"{reverse('workout_plans')}?{urlencode({'category': category})}")


@login_required
@require_POST
def delete_workout(request):
    routine_id = request.POST.get("routine_id", "")
    routine = get_object_or_404(WorkoutRoutine, pk=routine_id, user=request.user)
    routine.delete()
    sync_today_workout_log(request.user)
    messages.info(request, "Workout routine removed.")
    return redirect("workout_plans")


@login_required
def workout_plans_pdf(request):
    profile = provision_user_health_data(request.user)
    routines = list(WorkoutRoutine.objects.filter(user=request.user))
    stats = compute_weekly_stats(request.user)
    return build_workouts_pdf(
        routines,
        total_minutes=stats["total_minutes"],
        goal_minutes=stats["goal_minutes"],
        patient_name=profile.display_name,
    )


@guest_preview
@login_required
def reports_view(request):
    provision_user_health_data(request.user)
    q = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "All").strip() or "All"

    qs = HealthReport.objects.filter(user=request.user)
    if status_filter != "All":
        qs = qs.filter(status=status_filter)
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(provider__icontains=q) | Q(summary__icontains=q))

    context = {
        "active_page": "reports",
        "reports": list(qs),
        "search_query": q,
        "selected_status": status_filter,
        "status_choices": ["All", "Normal", "Slightly High", "Attention"],
    }
    return render(request, "healthmeate/reports.html", context)


@login_required
@require_POST
def add_report(request):
    name = request.POST.get("name", "").strip()
    date_raw = request.POST.get("report_date", "").strip()
    provider = request.POST.get("provider", "").strip() or "HealthMate Lab"
    status = request.POST.get("status", "Normal").strip() or "Normal"
    summary = request.POST.get("summary", "").strip() or "Reviewed and stored in HealthMate records."

    if name:
        try:
            rep_date = datetime.strptime(date_raw, "%Y-%m-%d").date() if date_raw else timezone.localdate()
        except ValueError:
            rep_date = timezone.localdate()

        base_slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "report"
        slug = f"{base_slug}-{HealthReport.objects.filter(user=request.user).count() + 1}-{secrets.token_hex(2)}"
        HealthReport.objects.create(
            user=request.user,
            slug=slug,
            name=name,
            report_date=rep_date,
            provider=provider,
            status=status,
            summary=summary,
            metrics_json=[["Primary Assessment", status, "Standard Reference", status]],
        )
        messages.success(request, f"Added lab report: {name}")
    else:
        messages.error(request, "Please enter a lab report name.")
    return redirect("reports")


@login_required
@require_POST
def delete_report(request):
    report_id = request.POST.get("report_id", "").strip()
    report = get_object_or_404(HealthReport, pk=report_id, user=request.user)
    report.delete()
    messages.info(request, "Lab report deleted.")
    return redirect("reports")


@login_required
def report_pdf(request, report_id):
    profile = provision_user_health_data(request.user)
    # Strict per-user isolation: filter by BOTH user AND slug
    report = HealthReport.objects.filter(user=request.user, slug=report_id).first()
    if report is None:
        raise Http404("Report not found")
    as_attachment = request.GET.get("download", "").strip() == "1"
    return build_report_pdf(
        report.to_pdf_dict(),
        patient_name=profile.display_name,
        as_attachment=as_attachment,
    )


# ---------------------------------------------------------------------------
# User Profile — view and edit personal / medical info
# ---------------------------------------------------------------------------

@login_required
def profile_view(request):
    """Show and update the logged-in user's personal & health profile.

    Strictly isolated: only the current user's profile is ever read/written.
    """
    profile = provision_user_health_data(request.user)

    if request.method == "POST":
        action = request.POST.get("action", "personal")

        if action == "personal":
            # ── Personal info ───────────────────────────────────────────────
            full_name = request.POST.get("full_name", "").strip()
            phone = request.POST.get("phone", "").strip()
            dob_raw = request.POST.get("date_of_birth", "").strip()
            gender = request.POST.get("gender", "").strip()
            address = request.POST.get("address", "").strip()

            if full_name:
                profile.full_name = full_name
                # Also sync to Django User.first_name so templates show the right name
                request.user.first_name = full_name[:30]
                request.user.save(update_fields=["first_name"])

            profile.phone = phone
            profile.gender = gender
            profile.address = address

            if dob_raw:
                try:
                    parsed_dob = datetime.strptime(dob_raw, "%Y-%m-%d").date()
                    if parsed_dob > timezone.localdate():
                        messages.error(request, "Date of birth cannot be in the future.")
                        return redirect("profile")
                    profile.date_of_birth = parsed_dob
                except ValueError:
                    messages.error(request, "Invalid date of birth format.")
                    return redirect("profile")
            else:
                profile.date_of_birth = None

            profile.save()
            messages.success(request, "Personal information updated successfully.")

        elif action == "medical":
            # ── Medical info ────────────────────────────────────────────────
            blood_group = request.POST.get("blood_group", "").strip()
            height_raw = request.POST.get("height_cm", "").strip()
            weight_raw = request.POST.get("weight_kg", "").strip()
            allergies = request.POST.get("allergies", "").strip()
            conditions = request.POST.get("medical_conditions", "").strip()
            medications = request.POST.get("current_medications", "").strip()

            profile.blood_group = blood_group
            profile.allergies = allergies
            profile.medical_conditions = conditions
            profile.current_medications = medications

            if height_raw:
                try:
                    profile.height_cm = max(50, min(250, int(height_raw)))
                except ValueError:
                    messages.error(request, "Height must be a number (cm).")
                    return redirect("profile")
            else:
                profile.height_cm = None

            if weight_raw:
                try:
                    from decimal import Decimal as _D, InvalidOperation
                    profile.weight_kg = max(_D("20"), min(_D("300"), _D(weight_raw)))
                except (ValueError, InvalidOperation):
                    messages.error(request, "Weight must be a number (kg).")
                    return redirect("profile")
            else:
                profile.weight_kg = None

            profile.save()
            messages.success(request, "Medical information updated successfully.")

        elif action == "emergency":
            # ── Emergency contact ───────────────────────────────────────────
            profile.emergency_contact_name = request.POST.get("emergency_contact_name", "").strip()
            profile.emergency_contact_phone = request.POST.get("emergency_contact_phone", "").strip()
            profile.emergency_contact_relation = request.POST.get("emergency_contact_relation", "").strip()
            profile.save()
            messages.success(request, "Emergency contact saved successfully.")

        elif action == "change_password":
            _change_password(request)

        return redirect("profile")

    # ── GET — render profile page ───────────────────────────────────────────
    # Recent data — still filtered by user=request.user for safety
    recent_appointments = list(
        Appointment.objects.filter(user=request.user)
        .select_related("doctor")
        .order_by("-created_at")[:5]
    )
    recent_reports = list(
        HealthReport.objects.filter(user=request.user).order_by("-report_date")[:3]
    )

    context = {
        "active_page": "profile",
        "profile": profile,
        "user": request.user,
        "has_usable_password": request.user.has_usable_password(),
        "today": timezone.localdate(),
        "recent_appointments": recent_appointments,
        "recent_reports": recent_reports,
        "blood_group_choices": profile.BLOOD_GROUP_CHOICES,
        "gender_choices": profile.GENDER_CHOICES,
    }
    return render(request, "healthmeate/profile.html", context)


@login_required
def settings_view(request):
    """Account, passport/profile photo, personal details, and security settings."""
    profile = provision_user_health_data(request.user)

    if request.method == "POST":
        action = request.POST.get("action", "personal")

        if action == "photo":
            if request.POST.get("remove_photo") == "1":
                if profile.profile_photo:
                    profile.profile_photo.delete(save=False)
                    profile.profile_photo = None
                    profile.save(update_fields=["profile_photo"])
                messages.info(request, "Profile photo removed.")
                return redirect("settings")

            uploaded_photo = request.FILES.get("profile_photo")
            if not uploaded_photo:
                messages.error(request, "Please choose an image file to upload.")
                return redirect("settings")

            if uploaded_photo.size > 5 * 1024 * 1024:
                messages.error(request, "Image size must be 5 MB or smaller.")
                return redirect("settings")

            try:
                from PIL import Image
                img = Image.open(uploaded_photo)
                img.verify()
                uploaded_photo.seek(0)
            except Exception:
                messages.error(request, "Invalid image file. Please upload a valid PNG, JPG, or WEBP photo.")
                return redirect("settings")

            if profile.profile_photo:
                profile.profile_photo.delete(save=False)
            profile.profile_photo = _compress_uploaded_image(uploaded_photo, max_dim=800)
            profile.save(update_fields=["profile_photo"])
            messages.success(request, "Passport/profile photo updated successfully.")
            return redirect("settings")

        elif action == "personal":
            full_name = request.POST.get("full_name", "").strip()
            email = request.POST.get("email", "").strip().lower()
            phone = request.POST.get("phone", "").strip()
            dob_raw = request.POST.get("date_of_birth", "").strip()
            gender = request.POST.get("gender", "").strip()
            blood_group = request.POST.get("blood_group", "").strip()
            address = request.POST.get("address", "").strip()

            emergency_name = request.POST.get("emergency_contact_name", "").strip()
            emergency_phone = request.POST.get("emergency_contact_phone", "").strip()
            emergency_relation = request.POST.get("emergency_contact_relation", "").strip()

            if not full_name:
                messages.error(request, "Full name cannot be empty.")
                return redirect("settings")

            if email:
                try:
                    validate_email(email)
                except ValidationError:
                    messages.error(request, "Please enter a valid email address.")
                    return redirect("settings")
                if User.objects.filter(email__iexact=email).exclude(pk=request.user.pk).exists():
                    messages.error(request, "Another account is already using that email address.")
                    return redirect("settings")
                request.user.email = email

            request.user.first_name = full_name[:30]
            request.user.save(update_fields=["first_name", "email"])

            profile.full_name = full_name
            profile.phone = phone
            profile.gender = gender
            profile.blood_group = blood_group
            profile.address = address
            profile.emergency_contact_name = emergency_name
            profile.emergency_contact_phone = emergency_phone
            profile.emergency_contact_relation = emergency_relation

            if dob_raw:
                try:
                    parsed_dob = datetime.strptime(dob_raw, "%Y-%m-%d").date()
                    if parsed_dob > timezone.localdate():
                        messages.error(request, "Date of birth cannot be in the future.")
                        return redirect("settings")
                    profile.date_of_birth = parsed_dob
                except ValueError:
                    messages.error(request, "Invalid date of birth format.")
                    return redirect("settings")
            else:
                profile.date_of_birth = None

            profile.save()
            messages.success(request, "Personal details saved successfully.")
            return redirect("settings")

        elif action == "change_password":
            _change_password(request)
            return redirect("settings")

        elif action == "preferences":
            if request.POST.get("disconnect_calendar") == "1":
                disconnect_google_calendar(request.user)
                messages.info(request, "Google Calendar has been disconnected from your account.")
                return redirect("settings")

            cal_enabled = request.POST.get("google_calendar_connected") == "on"
            has_raw_tokens = bool(profile.google_access_token or profile.google_refresh_token)
            if cal_enabled and not has_raw_tokens:
                if getattr(settings, "GOOGLE_CLIENT_ID", "").strip() and getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip():
                    return redirect(f"{reverse('google_calendar_connect')}?next={reverse('settings')}")
                messages.error(request, "Please connect your Google account before enabling calendar sync.")
                return redirect("settings")

            profile.google_calendar_connected = cal_enabled
            profile.save(update_fields=["google_calendar_connected"])
            if cal_enabled:
                synced_appts, synced_meds = sync_user_pending_calendar_items(request.user)
                if synced_appts or synced_meds:
                    messages.success(
                        request,
                        f"Google Calendar sync enabled! Synced {synced_meds} medicine alarm(s) and {synced_appts} appointment(s).",
                    )
                else:
                    messages.success(request, "Google Calendar sync is now active.")
            else:
                messages.info(request, "Google Calendar sync paused.")
            return redirect("settings")

    context = {
        "active_page": "settings",
        "profile": profile,
        "calendar_tokens_active": has_google_calendar_tokens(request.user),
        "has_usable_password": request.user.has_usable_password(),
        "blood_group_choices": profile.BLOOD_GROUP_CHOICES,
        "gender_choices": profile.GENDER_CHOICES,
    }
    return render(request, "healthmeate/settings.html", context)


def _require_admin_user(request):
    """Return None if user is authenticated staff/superuser, else redirect to login."""
    if not request.user.is_authenticated:
        return redirect(f"{reverse('login')}?next={request.path}")
    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(request, "Administrator access required.")
        return redirect("login")
    return None


@login_required
def admin_panel_view(request):
    """Dedicated Admin Dashboard Panel showing KPIs and searchable/filterable user directory."""
    guard = _require_admin_user(request)
    if guard is not None:
        return guard

    from django.db.models import Count

    all_users = list(
        User.objects.select_related("profile")
        .annotate(
            med_count=Count("medicines", distinct=True),
            appt_count=Count("appointments", distinct=True),
            report_count=Count("reports", distinct=True),
            rx_count=Count(
                "medicines",
                filter=Q(medicines__source="prescription"),
                distinct=True,
            ),
        )
        .order_by("-date_joined", "id")
    )

    total_users = len(all_users)
    active_users = 0
    working_users = 0
    google_users = 0
    non_google_users = 0
    calendar_synced_users = 0

    rows = []
    for u in all_users:
        prof = getattr(u, "profile", None)
        is_google = bool(
            prof and (prof.google_sub or prof.google_access_token or prof.google_refresh_token)
        )
        cal_synced = bool(prof and prof.google_calendar_connected)
        has_activity = bool(
            u.last_login
            or u.med_count > 0
            or u.appt_count > 0
            or u.report_count > 0
            or u.rx_count > 0
        )

        if u.is_active:
            active_users += 1
        if u.is_active and has_activity:
            working_users += 1
        if is_google:
            google_users += 1
        else:
            non_google_users += 1
        if cal_synced:
            calendar_synced_users += 1

        full_name = prof.display_name if prof else (u.first_name or u.username)
        initials = prof.initials if prof else (full_name[:2].upper() or "HM")
        rows.append(
            {
                "user": u,
                "profile": prof,
                "full_name": full_name,
                "initials": initials,
                "avatar_url": prof.photo_url if prof else "",
                "is_google": is_google,
                "cal_synced": cal_synced,
                "has_activity": has_activity,
                "phone": prof.phone if prof else "",
                "gender": prof.gender if prof else "",
                "blood_group": prof.blood_group if prof else "",
                "dob": prof.date_of_birth.strftime("%d %b %Y") if (prof and prof.date_of_birth) else "—",
                "med_count": u.med_count,
                "appt_count": u.appt_count,
                "report_count": u.report_count,
                "rx_count": u.rx_count,
            }
        )

    active_filter = request.GET.get("filter", "all").strip() or "all"
    search_q = request.GET.get("q", "").strip()

    filtered_rows = rows
    if active_filter == "google":
        filtered_rows = [r for r in filtered_rows if r["is_google"]]
    elif active_filter == "non_google":
        filtered_rows = [r for r in filtered_rows if not r["is_google"]]
    elif active_filter == "active":
        filtered_rows = [r for r in filtered_rows if r["user"].is_active]
    elif active_filter == "calendar":
        filtered_rows = [r for r in filtered_rows if r["cal_synced"]]

    if search_q:
        q_low = search_q.lower()
        filtered_rows = [
            r
            for r in filtered_rows
            if q_low in r["full_name"].lower()
            or q_low in (r["user"].email or "").lower()
            or q_low in (r["user"].username or "").lower()
        ]

    context = {
        "active_page": "admin_panel",
        "total_users": total_users,
        "active_users": active_users,
        "working_users": working_users,
        "google_users": google_users,
        "non_google_users": non_google_users,
        "calendar_synced_users": calendar_synced_users,
        "user_rows": filtered_rows,
        "active_filter": active_filter,
        "search_q": search_q,
    }
    return render(request, "healthmeate/admin_panel.html", context)


@login_required
@require_POST
def admin_toggle_user_active(request):
    """Allow staff/superuser to toggle a user's active/inactive status."""
    guard = _require_admin_user(request)
    if guard is not None:
        return guard

    target_id = request.POST.get("user_id", "").strip()
    target_user = get_object_or_404(User, pk=target_id)
    if target_user.pk == request.user.pk:
        messages.error(request, "You cannot deactivate your own admin account.")
        return redirect("admin_panel")

    target_user.is_active = not target_user.is_active
    target_user.save(update_fields=["is_active"])
    status_word = "activated" if target_user.is_active else "deactivated"
    messages.success(request, f"User {target_user.email or target_user.username} has been {status_word}.")

    next_filter = request.POST.get("filter", "all").strip()
    next_q = request.POST.get("q", "").strip()
    return redirect(f"{reverse('admin_panel')}?{urlencode({'filter': next_filter, 'q': next_q})}")


def custom_404_view(request, exception=None):
    """Render a branded HealthMate 404 error page."""
    return render(request, "404.html", status=404)
