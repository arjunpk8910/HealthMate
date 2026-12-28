from datetime import date, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..models import (
    Appointment,
    Doctor,
    HealthReport,
    MedicineSchedule,
    Notification,
    UserProfile,
    WeeklyActivityLog,
    WorkoutRoutine,
)

DOCTORS_SEED = [
    {
        "slug": "dr_smith",
        "name": "Dr. Smith",
        "specialty": "General Physician",
        "status": "Available",
        "rating": Decimal("4.8"),
        "reviews": "1.2k reviews",
        "hospital": "Apollo Hospital, Kochi",
        "location": "Kochi",
        "schedule": "Mon - Sat, 9AM - 5PM",
        "fee_inr": 500,
        "experience": "12 years",
        "qualifications": "MBBS, MD (General Medicine)",
        "bio": "Experienced general physician specializing in preventive care, fever management, chronic lifestyle disorders, and tele-consultations.",
        "avatar": "images/avatar_male.svg",
        "featured": True,
    },
    {
        "slug": "dr_priya",
        "name": "Dr. Priya",
        "specialty": "Cardiologist",
        "status": "Available",
        "rating": Decimal("4.8"),
        "reviews": "856 reviews",
        "hospital": "Care Plus Hospital, Kochi",
        "location": "Kochi",
        "schedule": "Mon - Sat, 9AM - 5PM",
        "fee_inr": 800,
        "experience": "10 years",
        "qualifications": "MBBS, MD, DM (Cardiology)",
        "bio": "Senior consultant cardiologist focused on hypertension, lipid disorders, ECG evaluation, and preventive heart health.",
        "avatar": "images/avatar_female.svg",
        "featured": True,
    },
    {
        "slug": "dr_rahul",
        "name": "Dr. Rahul",
        "specialty": "Dermatologist",
        "status": "Busy",
        "rating": Decimal("4.7"),
        "reviews": "743 reviews",
        "hospital": "Sunrise Hospital, Kochi",
        "location": "Kochi",
        "schedule": "Mon - Sat, 10AM - 6PM",
        "fee_inr": 650,
        "experience": "8 years",
        "qualifications": "MBBS, MD (Dermatology)",
        "bio": "Clinical dermatologist offering personalized skin, hair, and allergy treatments with evidence-based care.",
        "avatar": "images/avatar_male.svg",
        "featured": True,
    },
    {
        "slug": "dr_ananya",
        "name": "Dr. Ananya",
        "specialty": "Pediatrician",
        "status": "Available",
        "rating": Decimal("4.9"),
        "reviews": "612 reviews",
        "hospital": "Apollo Hospital, Kochi",
        "location": "Kochi",
        "schedule": "Mon - Sat, 9AM - 4PM",
        "fee_inr": 600,
        "experience": "9 years",
        "qualifications": "MBBS, MD (Pediatrics)",
        "bio": "Dedicated child specialist covering immunization, growth tracking, nutrition, and pediatric respiratory care.",
        "avatar": "images/avatar_female.svg",
        "featured": False,
    },
    {
        "slug": "dr_vikram",
        "name": "Dr. Vikram",
        "specialty": "Neurologist",
        "status": "Available",
        "rating": Decimal("4.8"),
        "reviews": "520 reviews",
        "hospital": "Care Plus Hospital, Ernakulam",
        "location": "Ernakulam",
        "schedule": "Tue - Sat, 10AM - 5PM",
        "fee_inr": 1000,
        "experience": "14 years",
        "qualifications": "MBBS, DM (Neurology)",
        "bio": "Neurologist treating migraines, sleep disorders, nerve pain, and preventive cerebrovascular wellness.",
        "avatar": "images/avatar_male.svg",
        "featured": False,
    },
    {
        "slug": "dr_rohan",
        "name": "Dr. Rohan",
        "specialty": "Orthopedic",
        "status": "Available",
        "rating": Decimal("4.7"),
        "reviews": "490 reviews",
        "hospital": "Sunrise Hospital, Kochi",
        "location": "Kochi",
        "schedule": "Mon - Fri, 9AM - 5PM",
        "fee_inr": 750,
        "experience": "11 years",
        "qualifications": "MBBS, MS (Orthopedics)",
        "bio": "Sports injury and joint specialist helping patients recover mobility through targeted physiotherapy and orthopedic care.",
        "avatar": "images/avatar_male.svg",
        "featured": False,
    },
    {
        "slug": "dr_meera",
        "name": "Dr. Meera",
        "specialty": "Gynecologist",
        "status": "Available",
        "rating": Decimal("4.9"),
        "reviews": "910 reviews",
        "hospital": "Care Plus Hospital, Kochi",
        "location": "Kochi",
        "schedule": "Mon - Sat, 10AM - 6PM",
        "fee_inr": 700,
        "experience": "13 years",
        "qualifications": "MBBS, MS (OBG)",
        "bio": "Women's health specialist focused on preventive screenings, prenatal wellness, and hormonal balance.",
        "avatar": "images/avatar_female.svg",
        "featured": False,
    },
]

SPECIALTIES = [
    {"name": "General Physician", "icon": "stethoscope"},
    {"name": "Cardiologist", "icon": "heart"},
    {"name": "Dermatologist", "icon": "derma"},
    {"name": "Pediatrician", "icon": "pediatric"},
    {"name": "Neurologist", "icon": "neuro"},
    {"name": "Orthopedic", "icon": "ortho"},
    {"name": "Gynecologist", "icon": "gyno"},
]

DAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def ensure_doctors_seeded():
    """Populate the Doctor table in MySQL idempotently and keep avatar paths current."""
    if not Doctor.objects.exists():
        for item in DOCTORS_SEED:
            Doctor.objects.get_or_create(slug=item["slug"], defaults=item)
        return

    avatar_map = {item["slug"]: item["avatar"] for item in DOCTORS_SEED}
    for doc in Doctor.objects.filter(avatar__contains="dr_"):
        doc.avatar = avatar_map.get(doc.slug, "images/avatar_male.svg")
        doc.save(update_fields=["avatar"])


def upcoming_appointments(user):
    now = timezone.localtime()
    return Appointment.objects.filter(
        Q(appointment_date__gt=now.date())
        | Q(appointment_date=now.date(), appointment_time__gte=now.time()),
        user=user,
        status=Appointment.STATUS_SCHEDULED,
    ).select_related("doctor")


def active_medicines(user, day):
    return MedicineSchedule.objects.filter(
        Q(start_date__isnull=True) | Q(start_date__lte=day),
        Q(end_date__isnull=True) | Q(end_date__gte=day),
        user=user,
        is_active=True,
        status__in=["Pending", "Synced", "Taken"],
    )


def build_welcome_chat_message():
    """Return an ephemeral session-only welcome message dict for the AI Health Bot."""
    return {
        "id": 1,
        "role": "assistant",
        "msg_type": "welcome_options",
        "text": "What would you like help with today? Ask a question or choose a starting point below.",
        "time_label": timezone.localtime().strftime("%I:%M %p").lstrip("0").lower(),
        "payload_json": {
            "options": [
                "Upload Prescription (Auto-Set Alarms)",
                "Upcoming Reminders & Schedule",
                "Book or Manage Doctor Appointment",
                "View Health Records & Reports",
            ]
        },
    }


def sync_today_workout_log(user):
    """Recalculate today's WeeklyActivityLog minutes from completed WorkoutRoutine rows."""
    today_idx = timezone.localdate().weekday()
    completed_minutes = sum(
        r.duration_min for r in WorkoutRoutine.objects.filter(user=user, completed=True)
    )
    log, _ = WeeklyActivityLog.objects.get_or_create(
        user=user,
        day_index=today_idx,
        defaults={"day_label": DAY_LABELS[today_idx], "minutes": completed_minutes, "done": completed_minutes > 0},
    )
    log.minutes = completed_minutes
    log.done = completed_minutes > 0
    log.save(update_fields=["minutes", "done"])
    return log


def compute_weekly_stats(user):
    """Return consistent weekly activity logs, totals, percentage, completed days, and streak."""
    logs = list(WeeklyActivityLog.objects.filter(user=user).order_by("day_index"))
    if len(logs) < 7:
        existing = {l.day_index for l in logs}
        for idx, label in enumerate(DAY_LABELS):
            if idx not in existing:
                WeeklyActivityLog.objects.get_or_create(
                    user=user,
                    day_index=idx,
                    defaults={"day_label": label, "minutes": 0, "done": False},
                )
        logs = list(WeeklyActivityLog.objects.filter(user=user).order_by("day_index"))

    goal_minutes = 150
    total_minutes = sum(item.minutes for item in logs)
    goal_percent = min(100, round((total_minutes / goal_minutes) * 100))
    days_completed = sum(1 for item in logs if item.done)

    # Calculate consecutive active days ending at today (or longest current streak in week)
    today_idx = timezone.localdate().weekday()
    streak = 0
    for idx in range(today_idx, -1, -1):
        if logs[idx].done:
            streak += 1
        else:
            break
    if streak == 0:
        for item in logs:
            if item.done:
                streak += 1
            else:
                streak = 0

    return {
        "weekly_activity": logs,
        "total_minutes": total_minutes,
        "goal_minutes": goal_minutes,
        "goal_percent": goal_percent,
        "days_completed": days_completed,
        "streak_days": streak,
    }


@transaction.atomic
def provision_user_health_data(user, full_name=None):
    """Ensure a user has a clean UserProfile and empty weekly logs in the database (no fake user data)."""
    ensure_doctors_seeded()

    resolved_name = (full_name or user.first_name or user.username or "Member").strip()
    profile, _ = UserProfile.objects.get_or_create(
        user=user,
        defaults={
            "full_name": resolved_name,
            "heart_rate": None,
            "steps": 0,
            "step_goal": 10000,
            "sleep_minutes": None,
            "sleep_score": None,
            "google_calendar_connected": False,
        },
    )

    if not user.weekly_logs.exists():
        for idx, label in enumerate(DAY_LABELS):
            WeeklyActivityLog.objects.create(
                user=user,
                day_index=idx,
                day_label=label,
                minutes=0,
                done=False,
            )

    return profile
