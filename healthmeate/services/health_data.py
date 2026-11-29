from datetime import date, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from ..models import (
    Appointment,
    ChatMessage,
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
        "avatar": "images/dr_smith.svg",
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
        "avatar": "images/dr_priya.svg",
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
        "avatar": "images/dr_rahul.svg",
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
        "avatar": "images/dr_ananya.svg",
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
        "avatar": "images/dr_vikram.svg",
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
        "avatar": "images/dr_smith.svg",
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
        "avatar": "images/dr_priya.svg",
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
    """Populate the Doctor table in MySQL idempotently if empty."""
    if Doctor.objects.exists():
        return
    for item in DOCTORS_SEED:
        Doctor.objects.get_or_create(slug=item["slug"], defaults=item)


def build_welcome_chat_message(user):
    """Create the initial AI Health Bot greeting card for a user."""
    return ChatMessage.objects.create(
        user=user,
        role=ChatMessage.ROLE_ASSISTANT,
        msg_type="welcome_options",
        text="Select an option below or upload your prescription to set medicine alarms:",
        time_label=timezone.localtime().strftime("%I:%M %p").lstrip("0").lower(),
        payload_json={
            "options": [
                "Upload Prescription (Auto-Set Alarms)",
                "Check Symptoms & Wellness",
                "Book or Manage Doctor Appointment",
                "View Health Records & Reports",
            ]
        },
    )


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
    """Ensure a user has a complete set of initial health records in MySQL."""
    ensure_doctors_seeded()

    resolved_name = (full_name or user.first_name or user.username or "Member").strip()
    profile, _ = UserProfile.objects.get_or_create(
        user=user,
        defaults={
            "full_name": resolved_name,
            "heart_rate": 72,
            "steps": 6240,
            "step_goal": 10000,
            "sleep_minutes": 435,
            "sleep_score": 85,
            "google_calendar_connected": True,
        },
    )

    if not user.medicines.exists():
        starter_meds = [
            {
                "name": "Paracetamol 500mg",
                "dose": "Morning Dose",
                "time_label": "08:00 AM",
                "instructions": "1 Tab after food",
                "status": "Taken",
                "taken": True,
                "synced_to_calendar": True,
                "source": "default",
                "sort_order": 1,
            },
            {
                "name": "Amoxicillin 250mg",
                "dose": "Afternoon Dose",
                "time_label": "02:00 PM",
                "instructions": "1 Cap before food",
                "status": "Pending",
                "taken": False,
                "synced_to_calendar": True,
                "source": "default",
                "sort_order": 2,
            },
            {
                "name": "Paracetamol 500mg",
                "dose": "Evening Dose",
                "time_label": "08:00 PM",
                "instructions": "1 Tab after food",
                "status": "Upcoming",
                "taken": False,
                "synced_to_calendar": False,
                "source": "default",
                "sort_order": 3,
            },
        ]
        for med in starter_meds:
            MedicineSchedule.objects.create(user=user, **med)

    if not user.appointments.exists():
        default_doc = Doctor.objects.filter(slug="dr_smith").first() or Doctor.objects.first()
        if default_doc:
            tomorrow = timezone.localdate() + timedelta(days=1)
            appt = Appointment.objects.create(
                user=user,
                doctor=default_doc,
                appointment_date=tomorrow,
                appointment_time=time(10, 30),
                visit_type=Appointment.VISIT_VIDEO,
                status=Appointment.STATUS_SCHEDULED,
                fee_inr=default_doc.fee_inr,
                meeting_id="HM-KOCHI-1030",
            )
            appt.meeting_id = f"HM-{default_doc.location[:5].upper()}-{1000 + appt.id}"
            appt.save(update_fields=["meeting_id"])

    if not user.workout_routines.exists():
        starter_routines = [
            {
                "slug": "cardio_morning",
                "title": "Morning Cardio & Stretch",
                "category": "Cardio",
                "duration_min": 15,
                "intensity": "Low-Medium Intensity",
                "calories": 120,
                "illustration": "cardio",
                "description": "Dynamic stretching, jump rope, and light jog. Focus on mobility.",
                "completed": True,
                "completed_at": "07:30 AM",
            },
            {
                "slug": "post_work_strength",
                "title": "Post-Work Strength",
                "category": "Strength",
                "duration_min": 25,
                "intensity": "Medium-High Intensity",
                "calories": 210,
                "illustration": "strength",
                "description": "Bodyweight squats, push-ups, dumbbell rows, core circuit.",
                "completed": False,
                "completed_at": "Pending",
            },
            {
                "slug": "post_meal_walk",
                "title": "Post-Meal Walking Goals",
                "category": "Walking",
                "duration_min": 20,
                "intensity": "Light Intensity",
                "calories": 90,
                "illustration": "walking",
                "description": "Brisk post-dinner walk. Ideal for digestion and metabolic health.",
                "completed": False,
                "completed_at": "Pending",
            },
            {
                "slug": "breathing_mindfulness",
                "title": "Breathing & Mindfulness",
                "category": "Mindfulness",
                "duration_min": 10,
                "intensity": "Relaxation",
                "calories": 35,
                "illustration": "mindfulness",
                "description": "Box breathing, posture alignment, and restorative cooling down.",
                "completed": True,
                "completed_at": "08:15 PM",
            },
        ]
        for r in starter_routines:
            WorkoutRoutine.objects.create(user=user, **r)

    if not user.weekly_logs.exists():
        today_idx = timezone.localdate().weekday()
        baseline_minutes = [20, 25, 15, 30, 20, 15, 15]
        for idx, label in enumerate(DAY_LABELS):
            if idx < today_idx:
                mins = baseline_minutes[idx]
                done = True
            elif idx == today_idx:
                mins = 25
                done = True
            else:
                mins = 0
                done = False
            WeeklyActivityLog.objects.create(
                user=user,
                day_index=idx,
                day_label=label,
                minutes=mins,
                done=done,
            )
        sync_today_workout_log(user)

    if not user.reports.exists():
        today = timezone.localdate()
        starter_reports = [
            {
                "slug": "cbc",
                "name": "Complete Blood Count (CBC)",
                "report_date": today - timedelta(days=5),
                "provider": "Dr. Smith",
                "status": "Normal",
                "summary": "Hemoglobin 14.2 g/dL, WBC 6,800 /mcL, Platelets 245,000 /mcL. All parameters within healthy reference range.",
                "metrics_json": [
                    ["Hemoglobin", "14.2 g/dL", "13.5 - 17.5 g/dL", "Normal"],
                    ["WBC Count", "6,800 /mcL", "4,500 - 11,000 /mcL", "Normal"],
                    ["Platelets", "245,000 /mcL", "150,000 - 450,000 /mcL", "Normal"],
                ],
            },
            {
                "slug": "lipid",
                "name": "Lipid Profile",
                "report_date": today - timedelta(days=11),
                "provider": "Care Plus Lab",
                "status": "Normal",
                "summary": "Total Cholesterol 176 mg/dL, HDL 52 mg/dL, LDL 102 mg/dL, Triglycerides 110 mg/dL.",
                "metrics_json": [
                    ["Total Cholesterol", "176 mg/dL", "< 200 mg/dL", "Normal"],
                    ["HDL Cholesterol", "52 mg/dL", "> 40 mg/dL", "Normal"],
                    ["LDL Cholesterol", "102 mg/dL", "< 130 mg/dL", "Normal"],
                ],
            },
            {
                "slug": "glucose",
                "name": "Blood Glucose (Fasting)",
                "report_date": today - timedelta(days=17),
                "provider": "Apollo Lab",
                "status": "Slightly High",
                "summary": "Fasting plasma glucose is mildly elevated at 108 mg/dL. Post-meal walking and reduced refined sugar advised.",
                "metrics_json": [
                    ["Fasting Blood Sugar", "108 mg/dL", "70 - 99 mg/dL", "Slightly High"],
                    ["HbA1c (Est.)", "5.8 %", "< 5.7 %", "Borderline"],
                ],
            },
        ]
        for rep in starter_reports:
            HealthReport.objects.create(user=user, **rep)

    if not user.chat_messages.exists():
        build_welcome_chat_message(user)

    if not user.notifications.exists():
        Notification.objects.create(
            user=user,
            title="Medicine Reminder",
            message="Amoxicillin 250mg due at 02:00 PM",
            category="medicine",
        )
        Notification.objects.create(
            user=user,
            title="Upcoming Video Consult",
            message="Dr. Smith • Tomorrow at 10:30 AM",
            category="appointment",
        )

    return profile
