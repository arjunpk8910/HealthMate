from datetime import date, datetime, time
from pathlib import Path
import re
import secrets
from urllib.parse import urlencode

import requests as http_requests

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login as auth_login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.mail import send_mail
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import url_has_allowed_host_and_scheme, urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.http import require_POST

from .models import (
    Appointment,
    ChatMessage,
    Doctor,
    HealthReport,
    MedicineSchedule,
    Notification,
    UserProfile,
    WorkoutRoutine,
)
from .services.gemini_bot import extract_prescription_items, generate_health_reply
from .services.health_data import (
    SPECIALTIES,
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
    today = timezone.localdate()
    upcoming = (
        Appointment.objects.filter(
            user=user,
            status=Appointment.STATUS_SCHEDULED,
            appointment_date__gte=today,
        )
        .select_related("doctor")
        .first()
    )
    if upcoming:
        return upcoming
    return (
        Appointment.objects.filter(user=user, status=Appointment.STATUS_SCHEDULED)
        .select_related("doctor")
        .first()
    )


# ---------------------------------------------------------------------------
# Authentication Views (Opening Pages)
# ---------------------------------------------------------------------------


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

        if not error and len(password) < 6:
            error = "Password must be at least 6 characters long."

        if not error and User.objects.filter(Q(email__iexact=email_value) | Q(username__iexact=email_value)).exists():
            error = "An account with this email already exists. Please login."

        if error:
            messages.error(request, error)
        else:
            user = User.objects.create_user(
                username=email_value,
                email=email_value,
                password=password,
                first_name=full_name[:30],
            )
            provision_user_health_data(user, full_name=full_name)
            auth_login(request, user)
            messages.success(request, f"Welcome to HealthMate, {full_name.split()[0]}! Connect Google Calendar or skip to continue.")
            return redirect("connect_google")

    return render(
        request,
        "healthmeate/auth_register.html",
        {"full_name": full_name, "email_value": email_value},
    )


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
        if len(password) < 6:
            messages.error(request, "Password must be at least 6 characters long.")
        elif password != confirm_password:
            messages.error(request, "Passwords do not match.")
        else:
            user.set_password(password)
            user.save()
            messages.success(request, "Your password has been reset successfully. Please login.")
            return redirect("login")

    return render(
        request,
        "healthmeate/auth_reset_password.html",
        {"valid_link": valid_link},
    )


def logout_view(request):
    if request.user.is_authenticated:
        auth_logout(request)
    messages.info(request, "You have been logged out safely.")
    return redirect("login")


@login_required
def connect_google_view(request):
    """Step 4 onboarding: Connect Google Calendar or Skip for Now."""
    profile = provision_user_health_data(request.user)
    if request.method == "POST":
        action = request.POST.get("action", "skip")
        if action == "connect":
            profile.google_calendar_connected = True
            profile.save(update_fields=["google_calendar_connected"])
            messages.success(request, "Google Calendar connected! Medicine alarms & appointments will sync automatically.")
        else:
            profile.google_calendar_connected = False
            profile.save(update_fields=["google_calendar_connected"])
            messages.info(request, "You can connect Google Calendar anytime from your Dashboard.")
        return redirect("dashboard")

    return render(request, "healthmeate/auth_connect_google.html", {"profile": profile})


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
    if not state:
        return False, "login"
    if expected_state and secrets.compare_digest(state, expected_state):
        return True, "login"
    signer = TimestampSigner(salt="healthmate-google-oauth")
    try:
        unsigned = signer.unsign(state, max_age=600)
        origin = unsigned.split(":", 1)[0]
        return True, ("register" if origin == "register" else "login")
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
        "redirect_uri": _get_google_redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
        "state": state,
    }
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"
    return redirect(auth_url)


def google_oauth_callback(request):
    """Handle Google OAuth 2.0 callback, verify identity, and sign in or create HealthMate user."""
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
        auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        messages.success(request, f"Welcome to HealthMate, {first_name}! Your account is ready.")

    next_url = request.session.pop("google_oauth_next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("dashboard")


# ---------------------------------------------------------------------------
# Core Application Views (Protected + MySQL Backed)
# ---------------------------------------------------------------------------


@login_required
def dashboard(request):
    profile = provision_user_health_data(request.user)
    medicines = list(MedicineSchedule.objects.filter(user=request.user))
    booking = _get_active_appointment(request.user)
    reports = list(HealthReport.objects.filter(user=request.user)[:5])

    context = {
        "active_page": "dashboard",
        "user_name": profile.first_name_display,
        "profile": profile,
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


@login_required
@require_POST
def toggle_medicine(request):
    med_id = request.POST.get("med_id", "")
    med = get_object_or_404(MedicineSchedule, pk=med_id, user=request.user)
    med.taken = not med.taken
    med.status = "Taken" if med.taken else "Pending"
    med.save(update_fields=["taken", "status"])
    return redirect("dashboard")


@login_required
@require_POST
def add_medicine(request):
    name = request.POST.get("name", "").strip()
    dose = request.POST.get("dose", "Daily Dose").strip() or "Daily Dose"
    time_label = request.POST.get("time_label", "08:00 AM").strip() or "08:00 AM"
    instructions = request.POST.get("instructions", "").strip()

    if name:
        MedicineSchedule.objects.create(
            user=request.user,
            name=name,
            dose=dose,
            time_label=time_label,
            instructions=instructions,
            status="Pending",
            taken=False,
            source="manual",
            sort_order=MedicineSchedule.objects.filter(user=request.user).count() + 1,
        )
        messages.success(request, f"Added {name} ({time_label}) to your schedule.")
    return redirect("dashboard")


@login_required
@require_POST
def delete_medicine(request):
    med_id = request.POST.get("med_id", "")
    med = get_object_or_404(MedicineSchedule, pk=med_id, user=request.user)
    med.delete()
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
    profile.google_calendar_connected = not profile.google_calendar_connected
    profile.save(update_fields=["google_calendar_connected"])
    state_label = "connected" if profile.google_calendar_connected else "paused"
    messages.info(request, f"Google Calendar sync is now {state_label}.")
    return redirect("dashboard")


@login_required
@require_POST
def mark_notifications_read(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or reverse("dashboard")
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = reverse("dashboard")
    return redirect(next_url)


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

        doctor = Doctor.objects.filter(slug=doctor_slug).first() or Doctor.objects.first()
        if not doctor:
            messages.error(request, "No doctors are currently available.")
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

        reason = request.POST.get("reason", "").strip()[:255]

        with transaction.atomic():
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

        Notification.objects.create(
            user=request.user,
            title="Appointment Confirmed",
            message=f"{doctor.name} • {appt.date_display} at {appt.time_display}",
            category="appointment",
        )

        messages.success(
            request,
            f"Appointment confirmed with {doctor.name} on {appt.date_display} at {appt.time_display} (Fee: ₹{doctor.fee_inr}).",
        )
        return redirect("dr_booking")

    q = request.GET.get("q", "").strip()
    specialty = request.GET.get("specialty", "").strip()
    location = request.GET.get("location", "").strip()
    show_all = request.GET.get("all", "").strip() == "1"

    qs = Doctor.objects.all()
    has_filters = bool(q or specialty or location or show_all)

    if q:
        qs = qs.filter(
            Q(name__icontains=q) | Q(specialty__icontains=q) | Q(hospital__icontains=q)
        )
    if specialty and specialty != "All Specialities":
        qs = qs.filter(specialty=specialty)
    if location and location != "Any Location":
        qs = qs.filter(location=location)
    if not has_filters:
        qs = qs.filter(featured=True)

    locations = sorted(Doctor.objects.values_list("location", flat=True).distinct())
    booking = _get_active_appointment(request.user)
    upcoming_bookings = list(
        Appointment.objects.filter(user=request.user, status=Appointment.STATUS_SCHEDULED)
        .select_related("doctor")
    )

    context = {
        "active_page": "dr_booking",
        "doctors": list(qs),
        "specialties": SPECIALTIES,
        "locations": locations,
        "selected_specialty": specialty,
        "selected_location": location,
        "search_query": q,
        "has_filters": has_filters,
        "show_all": show_all,
        "booking": booking,
        "upcoming_bookings": upcoming_bookings,
        "default_date": (timezone.localdate() + timezone.timedelta(days=1)).strftime("%Y-%m-%d"),
    }
    return render(request, "healthmeate/dr_booking.html", context)


@login_required
@require_POST
def cancel_booking(request):
    appt_id = request.POST.get("appointment_id", "").strip()
    if appt_id:
        appt = get_object_or_404(Appointment, pk=appt_id, user=request.user)
    else:
        appt = _get_active_appointment(request.user)

    if appt:
        appt.status = Appointment.STATUS_CANCELLED
        appt.save(update_fields=["status"])
        Notification.objects.create(
            user=request.user,
            title="Appointment Cancelled",
            message=f"Cancelled {appt.doctor.name} on {appt.date_display}",
            category="appointment",
        )
        messages.info(request, f"Your appointment with {appt.doctor.name} has been cancelled.")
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


@login_required
def ai_bot(request):
    provision_user_health_data(request.user)
    if not ChatMessage.objects.filter(user=request.user).exists():
        build_welcome_chat_message(request.user)

    started_key = f"bot_started_{request.user.id}"
    state_key = f"bot_state_{request.user.id}"

    if request.method == "POST":
        request.session[started_key] = True
        prompt = request.POST.get("prompt", "").strip()
        uploaded_file = request.FILES.get("prescription_file")
        now_label = _format_human_time()

        if uploaded_file:
            upload_dir = Path(settings.MEDIA_ROOT) / "prescriptions" / f"user_{request.user.id}"
            upload_dir.mkdir(parents=True, exist_ok=True)
            fs = FileSystemStorage(
                location=upload_dir,
                base_url=f"{settings.MEDIA_URL}prescriptions/user_{request.user.id}/",
            )
            saved_name = fs.save(uploaded_file.name, uploaded_file)
            file_url = fs.url(saved_name)
            saved_path = upload_dir / saved_name
            size_mb = round(uploaded_file.size / (1024 * 1024), 2)
            size_label = f"{size_mb} MB" if size_mb >= 0.1 else f"{max(1, uploaded_file.size // 1024)} KB"

            ChatMessage.objects.create(
                user=request.user,
                role=ChatMessage.ROLE_USER,
                msg_type="prescription_upload",
                file_name=uploaded_file.name,
                file_size=size_label,
                file_url=file_url,
                text=prompt or "Please extract schedule and set reminders.",
                time_label=now_label,
            )

            extracted_items = extract_prescription_items(saved_path, uploaded_file.name, prompt)
            ChatMessage.objects.create(
                user=request.user,
                role=ChatMessage.ROLE_ASSISTANT,
                msg_type="extracted_schedule",
                file_name=uploaded_file.name,
                time_label=now_label,
                payload_json={
                    "source_file": uploaded_file.name,
                    "items": extracted_items,
                    "synced": False,
                },
            )
            request.session[state_key] = {"topic": None, "step": 0, "data": {}}
        elif prompt:
            ChatMessage.objects.create(
                user=request.user,
                role=ChatMessage.ROLE_USER,
                msg_type="text",
                text=prompt,
                time_label=now_label,
            )
            current_state = request.session.get(state_key) or {"topic": None, "step": 0, "data": {}}
            reply, updated_state = generate_health_reply(prompt, user=request.user, state=current_state)
            request.session[state_key] = updated_state
            ChatMessage.objects.create(
                user=request.user,
                role=ChatMessage.ROLE_ASSISTANT,
                msg_type="text",
                text=reply,
                time_label=now_label,
            )

        return redirect("ai_bot")

    bot_started = bool(request.session.get(started_key, False))
    chat_history = list(ChatMessage.objects.filter(user=request.user))
    latest_rx = (
        ChatMessage.objects.filter(user=request.user, msg_type="extracted_schedule")
        .order_by("-id")
        .first()
    )
    calendar_synced = bool(latest_rx and latest_rx.payload_json.get("synced"))

    context = {
        "active_page": "ai_bot",
        "bot_started": bot_started,
        "chat_history": chat_history,
        "calendar_synced": calendar_synced,
    }
    return render(request, "healthmeate/ai_bot.html", context)


@login_required
@require_POST
def start_bot(request):
    request.session[f"bot_started_{request.user.id}"] = True
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return HttpResponse('{"ok": true}', content_type="application/json")
    return redirect("ai_bot")


@login_required
@require_POST
def sync_prescription_calendar(request):
    msg_id = request.POST.get("message_id", "").strip()
    if msg_id:
        rx_msg = ChatMessage.objects.filter(
            pk=msg_id, user=request.user, msg_type="extracted_schedule"
        ).first()
    else:
        rx_msg = (
            ChatMessage.objects.filter(user=request.user, msg_type="extracted_schedule")
            .order_by("-id")
            .first()
        )

    items = (rx_msg.payload_json or {}).get("items", []) if rx_msg else []
    if not items:
        items = [
            {
                "name": "Paracetamol 500mg",
                "dose": "Morning Dose",
                "time_label": "08:00 AM",
                "instructions": "1 Tab after food",
            },
            {
                "name": "Amoxicillin 250mg",
                "dose": "Afternoon Dose",
                "time_label": "02:00 PM",
                "instructions": "1 Cap before food",
            },
        ]

    added_count = 0
    for idx, entry in enumerate(items, start=1):
        name = str(entry.get("name", "")).strip()
        if not name:
            continue
        time_label = str(entry.get("time_label", "08:00 AM")).strip() or "08:00 AM"
        dose = str(entry.get("dose", "Prescription Dose")).strip() or "Prescription Dose"
        instructions = str(entry.get("instructions", entry.get("details", ""))).strip()

        med, created = MedicineSchedule.objects.get_or_create(
            user=request.user,
            name=name,
            time_label=time_label,
            defaults={
                "dose": dose,
                "instructions": instructions,
                "status": "Synced",
                "taken": False,
                "synced_to_calendar": True,
                "source": "prescription",
                "sort_order": MedicineSchedule.objects.filter(user=request.user).count() + idx,
            },
        )
        if not created:
            med.synced_to_calendar = True
            if not med.taken:
                med.status = "Synced"
            med.save(update_fields=["synced_to_calendar", "status"])
        added_count += 1

    if rx_msg:
        payload = dict(rx_msg.payload_json or {})
        payload["synced"] = True
        rx_msg.payload_json = payload
        rx_msg.save(update_fields=["payload_json"])

    profile = provision_user_health_data(request.user)
    if not profile.google_calendar_connected:
        profile.google_calendar_connected = True
        profile.save(update_fields=["google_calendar_connected"])

    Notification.objects.create(
        user=request.user,
        title="Prescription Synced",
        message=f"{added_count} medicine reminder(s) synced to Today's Schedule & Calendar.",
        category="medicine",
    )
    messages.success(request, "Prescription reminders synced to Google Calendar & Today's Medicine Schedule.")
    return redirect("ai_bot")


@login_required
@require_POST
def edit_prescription(request):
    msg_id = request.POST.get("message_id", "").strip()
    rx_msg = get_object_or_404(
        ChatMessage, pk=msg_id, user=request.user, msg_type="extracted_schedule"
    )

    names = request.POST.getlist("med_name")
    doses = request.POST.getlist("med_dose")
    times = request.POST.getlist("med_time")
    instructions_list = request.POST.getlist("med_instructions")

    updated_items = []
    for i, raw_name in enumerate(names):
        name = raw_name.strip()
        if not name:
            continue
        dose = doses[i].strip() if i < len(doses) and doses[i].strip() else "Daily Dose"
        t_lbl = times[i].strip() if i < len(times) and times[i].strip() else "08:00 AM"
        instr = instructions_list[i].strip() if i < len(instructions_list) and instructions_list[i].strip() else "As prescribed"
        updated_items.append(
            {
                "name": name,
                "dose": dose,
                "time_label": t_lbl,
                "instructions": instr,
                "details": f"{instr} • {t_lbl}",
            }
        )

    if updated_items:
        payload = dict(rx_msg.payload_json or {})
        payload["items"] = updated_items
        payload["synced"] = False
        rx_msg.payload_json = payload
        rx_msg.save(update_fields=["payload_json"])
        messages.success(request, "Prescription schedule details updated. Click Confirm & Sync to update reminders.")
    return redirect("ai_bot")


@login_required
@require_POST
def reset_chat(request):
    ChatMessage.objects.filter(user=request.user).delete()
    build_welcome_chat_message(request.user)
    request.session.pop(f"bot_started_{request.user.id}", None)
    request.session.pop(f"bot_state_{request.user.id}", None)
    messages.info(request, "AI Health Bot conversation reset.")
    return redirect("ai_bot")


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

    if category and category != "All Routines":
        return redirect(f"{reverse('workout_plans')}?category={category}")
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
    return redirect(f"{reverse('workout_plans')}?category={category}")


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


@login_required
def reports_view(request):
    provision_user_health_data(request.user)
    reports = list(HealthReport.objects.filter(user=request.user))
    context = {
        "active_page": "reports",
        "reports": reports,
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
        slug = f"{base_slug}-{HealthReport.objects.filter(user=request.user).count() + 1}"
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
    return redirect("reports")


@login_required
def report_pdf(request, report_id):
    profile = provision_user_health_data(request.user)
    # Strict per-user isolation: filter by BOTH user AND slug
    report = HealthReport.objects.filter(user=request.user, slug=report_id).first()
    if report is None:
        raise Http404("Report not found")
    return build_report_pdf(report.to_pdf_dict(), patient_name=profile.display_name)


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
                    profile.date_of_birth = datetime.strptime(dob_raw, "%Y-%m-%d").date()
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
            # ── Change password — requires current password ──────────────────
            current_pw = request.POST.get("current_password", "")
            new_pw = request.POST.get("new_password", "")
            confirm_pw = request.POST.get("confirm_password", "")

            if not request.user.check_password(current_pw):
                messages.error(request, "Current password is incorrect.")
            elif len(new_pw) < 6:
                messages.error(request, "New password must be at least 6 characters.")
            elif new_pw != confirm_pw:
                messages.error(request, "New passwords do not match.")
            else:
                request.user.set_password(new_pw)
                request.user.save()
                # Re-login so the session stays valid after password change
                from django.contrib.auth import update_session_auth_hash
                update_session_auth_hash(request, request.user)
                messages.success(request, "Password changed successfully. You are still logged in.")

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
        "recent_appointments": recent_appointments,
        "recent_reports": recent_reports,
        "blood_group_choices": profile.BLOOD_GROUP_CHOICES,
        "gender_choices": profile.GENDER_CHOICES,
    }
    return render(request, "healthmeate/profile.html", context)
