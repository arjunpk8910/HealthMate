from datetime import date, datetime, time
from pathlib import Path
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login as auth_login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.core.mail import send_mail
from django.core.validators import validate_email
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
            messages.success(request, f"Welcome to HealthMate, {full_name.split()[0]}! Your account is ready.")
            return redirect("dashboard")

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
        "heart_rate": profile.heart_rate,
        "heart_rate_status": profile.heart_rate_status,
        "steps": profile.steps_formatted,
        "step_goal": profile.step_goal_formatted,
        "steps_percent": profile.steps_percent,
        "steps_deg": profile.steps_deg,
        "sleep_duration": profile.sleep_duration,
        "sleep_quality": profile.sleep_quality_label,
        "sleep_score": f"{profile.sleep_score}%",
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
        hr = int(request.POST.get("heart_rate", profile.heart_rate))
        steps = int(request.POST.get("steps", profile.steps))
        step_goal = int(request.POST.get("step_goal", profile.step_goal))
        sleep_hours = float(request.POST.get("sleep_hours", profile.sleep_minutes / 60))

        profile.heart_rate = max(35, min(220, hr))
        profile.steps = max(0, min(100000, steps))
        profile.step_goal = max(1000, min(100000, step_goal))
        profile.sleep_minutes = max(60, min(960, round(sleep_hours * 60)))
        profile.sleep_score = min(99, max(45, round((profile.sleep_minutes / 480) * 90)))
        profile.save()
        messages.success(request, "Health metrics updated.")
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

        appt = Appointment.objects.create(
            user=request.user,
            doctor=doctor,
            appointment_date=parsed_date,
            appointment_time=parsed_time,
            visit_type=visit_type,
            status=Appointment.STATUS_SCHEDULED,
            fee_inr=doctor.fee_inr,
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

    if request.method == "POST":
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
        elif prompt:
            ChatMessage.objects.create(
                user=request.user,
                role=ChatMessage.ROLE_USER,
                msg_type="text",
                text=prompt,
                time_label=now_label,
            )
            reply = generate_health_reply(prompt, user=request.user)
            ChatMessage.objects.create(
                user=request.user,
                role=ChatMessage.ROLE_ASSISTANT,
                msg_type="text",
                text=reply,
                time_label=now_label,
            )

        return redirect("ai_bot")

    chat_history = list(ChatMessage.objects.filter(user=request.user))
    latest_rx = (
        ChatMessage.objects.filter(user=request.user, msg_type="extracted_schedule")
        .order_by("-id")
        .first()
    )
    calendar_synced = bool(latest_rx and latest_rx.payload_json.get("synced"))

    context = {
        "active_page": "ai_bot",
        "chat_history": chat_history,
        "calendar_synced": calendar_synced,
    }
    return render(request, "healthmeate/ai_bot.html", context)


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
