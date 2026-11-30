from datetime import datetime
from urllib.parse import quote_plus

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class UserProfile(models.Model):
    """Extended health profile and daily vitals stored per authenticated user.

    Every row is locked to exactly one Django User via OneToOneField.
    All queries MUST filter by user=request.user so data never crosses users.
    """

    BLOOD_GROUP_CHOICES = [
        ("", "Not set"),
        ("A+", "A+"), ("A-", "A-"),
        ("B+", "B+"), ("B-", "B-"),
        ("AB+", "AB+"), ("AB-", "AB-"),
        ("O+", "O+"), ("O-", "O-"),
    ]
    GENDER_CHOICES = [
        ("", "Prefer not to say"),
        ("Male", "Male"),
        ("Female", "Female"),
        ("Other", "Other"),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    # ── Personal Info ─────────────────────────────────────────────────────────
    full_name = models.CharField(max_length=120)
    phone = models.CharField(max_length=30, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True, default="")
    blood_group = models.CharField(max_length=5, choices=BLOOD_GROUP_CHOICES, blank=True, default="")
    address = models.TextField(blank=True)

    # ── Medical Info ──────────────────────────────────────────────────────────
    height_cm = models.PositiveIntegerField(null=True, blank=True)   # e.g. 170
    weight_kg = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)  # e.g. 68.5
    allergies = models.TextField(blank=True)       # comma-separated or free text
    medical_conditions = models.TextField(blank=True)   # diabetes, hypertension, etc.
    current_medications = models.TextField(blank=True)  # any long-term medicines

    # ── Emergency Contact ─────────────────────────────────────────────────────
    emergency_contact_name = models.CharField(max_length=100, blank=True)
    emergency_contact_phone = models.CharField(max_length=30, blank=True)
    emergency_contact_relation = models.CharField(max_length=60, blank=True)

    # ── Daily Vitals (logged by user, empty until recorded) ───────────────────
    heart_rate = models.PositiveIntegerField(null=True, blank=True)
    steps = models.PositiveIntegerField(default=0)
    step_goal = models.PositiveIntegerField(default=10000)
    sleep_minutes = models.PositiveIntegerField(null=True, blank=True)
    sleep_score = models.PositiveIntegerField(null=True, blank=True)

    # ── Integrations ──────────────────────────────────────────────────────────
    google_sub = models.CharField(max_length=64, blank=True, db_index=True)
    avatar_url = models.URLField(max_length=500, blank=True)
    google_calendar_connected = models.BooleanField(default=False)
    google_access_token = models.TextField(blank=True, default="")
    google_refresh_token = models.TextField(blank=True, default="")
    google_token_expiry = models.DateTimeField(null=True, blank=True)

    # ── Timestamps ────────────────────────────────────────────────────────────
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "hm_user_profiles"

    def __str__(self):
        return f"{self.full_name} ({self.user.email})"

    @property
    def display_name(self):
        name = (self.full_name or self.user.first_name or self.user.email or "Member").strip()
        return name

    @property
    def first_name_display(self):
        return self.display_name.split()[0]

    @property
    def initials(self):
        parts = [p[0].upper() for p in self.display_name.split() if p]
        return "".join(parts[:2]) or "HM"

    @property
    def age(self):
        """Calculate age from date_of_birth."""
        if not self.date_of_birth:
            return None
        today = datetime.today().date()
        dob = self.date_of_birth
        return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

    @property
    def bmi(self):
        """Calculate Body Mass Index if height and weight are set."""
        if self.height_cm and self.weight_kg:
            h = self.height_cm / 100
            return round(float(self.weight_kg) / (h * h), 1)
        return None

    @property
    def bmi_label(self):
        b = self.bmi
        if b is None:
            return ""
        if b < 18.5:
            return "Underweight"
        if b < 25:
            return "Normal"
        if b < 30:
            return "Overweight"
        return "Obese"

    @property
    def steps_formatted(self):
        return f"{self.steps:,}"

    @property
    def step_goal_formatted(self):
        return f"{self.step_goal:,}"

    @property
    def steps_percent_num(self):
        if self.step_goal <= 0:
            return 0
        return min(100, round((self.steps / self.step_goal) * 100))

    @property
    def steps_percent(self):
        return f"{self.steps_percent_num}%"

    @property
    def steps_deg(self):
        deg = min(360, round((self.steps_percent_num / 100) * 360))
        return f"{deg}deg"

    @property
    def sleep_duration(self):
        if self.sleep_minutes is None:
            return "--h --m"
        hours = self.sleep_minutes // 60
        mins = self.sleep_minutes % 60
        return f"{hours}h {mins}m"

    @property
    def sleep_hours_input(self):
        if self.sleep_minutes is None:
            return ""
        return f"{round(self.sleep_minutes / 60, 2)}"

    @property
    def sleep_quality_label(self):
        if self.sleep_score is None:
            return "Not logged yet"
        if self.sleep_score >= 80:
            return "Good Quality"
        if self.sleep_score >= 60:
            return "Fair Quality"
        return "Needs Rest"

    @property
    def heart_rate_status(self):
        if self.heart_rate is None:
            return "Not logged yet"
        if 60 <= self.heart_rate <= 100:
            return "Normal • Resting"
        if self.heart_rate < 60:
            return "Low • Resting"
        return "Elevated • Monitor"


class Doctor(models.Model):
    """Doctor directory stored in MySQL."""

    STATUS_AVAILABLE = "Available"
    STATUS_BUSY = "Busy"
    STATUS_CHOICES = [
        (STATUS_AVAILABLE, "Available"),
        (STATUS_BUSY, "Busy"),
    ]

    slug = models.SlugField(max_length=60, unique=True)
    name = models.CharField(max_length=120)
    specialty = models.CharField(max_length=80)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_AVAILABLE)
    rating = models.DecimalField(max_digits=3, decimal_places=1, default=4.8)
    reviews = models.CharField(max_length=40, default="500 reviews")
    hospital = models.CharField(max_length=150)
    location = models.CharField(max_length=80)
    schedule = models.CharField(max_length=100)
    available_days = models.CharField(max_length=120, default="Mon–Sat")
    available_slots = models.CharField(max_length=200, default="09:30, 10:30, 11:30, 14:30, 16:00, 17:30")
    fee_inr = models.PositiveIntegerField(default=500)
    experience = models.CharField(max_length=40, default="10 years")
    qualifications = models.CharField(max_length=150, default="MBBS, MD")
    bio = models.TextField(blank=True)
    avatar = models.CharField(max_length=150, default="images/dr_smith.svg")
    featured = models.BooleanField(default=False)

    class Meta:
        db_table = "hm_doctors"
        ordering = ["-featured", "id"]

    def __str__(self):
        return f"{self.name} ({self.specialty})"


class Appointment(models.Model):
    """Patient doctor appointments stored per user in MySQL."""

    VISIT_VIDEO = "Video Consult"
    VISIT_CLINIC = "In-Clinic Visit"
    VISIT_CHOICES = [
        (VISIT_VIDEO, "Video Consult"),
        (VISIT_CLINIC, "In-Clinic Visit"),
    ]

    STATUS_SCHEDULED = "Scheduled"
    STATUS_COMPLETED = "Completed"
    STATUS_CANCELLED = "Cancelled"
    STATUS_CHOICES = [
        (STATUS_SCHEDULED, "Scheduled"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="appointments",
    )
    doctor = models.ForeignKey(
        Doctor,
        on_delete=models.CASCADE,
        related_name="appointments",
    )
    appointment_date = models.DateField()
    appointment_time = models.TimeField()
    visit_type = models.CharField(max_length=30, choices=VISIT_CHOICES, default=VISIT_VIDEO)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_SCHEDULED)
    fee_inr = models.PositiveIntegerField(default=500)
    meeting_id = models.CharField(max_length=40, blank=True)
    google_event_id = models.CharField(max_length=160, blank=True, default="")
    reason = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "hm_appointments"
        ordering = ["appointment_date", "appointment_time", "-created_at"]

    def clean(self):
        super().clean()
        if self.status != self.STATUS_CANCELLED and self.doctor_id and self.appointment_date and self.appointment_time:
            conflict = Appointment.objects.filter(
                doctor_id=self.doctor_id,
                appointment_date=self.appointment_date,
                appointment_time=self.appointment_time,
            ).exclude(status=self.STATUS_CANCELLED)
            if self.pk:
                conflict = conflict.exclude(pk=self.pk)
            if conflict.exists():
                raise ValidationError(
                    "This doctor is already booked for the selected date and time slot. Please choose another slot."
                )

    def __str__(self):
        return f"{self.user.email} -> {self.doctor.name} ({self.appointment_date})"

    @property
    def date_display(self):
        return self.appointment_date.strftime("%d %b %Y")

    @property
    def time_display(self):
        return self.appointment_time.strftime("%I:%M %p")

    @property
    def dashboard_time(self):
        return f"{self.date_display} • {self.time_display}"

    @property
    def google_calendar_url(self):
        start_dt = datetime.combine(self.appointment_date, self.appointment_time)
        start_str = start_dt.strftime("%Y%m%dT%H%M00")
        end_hour = (start_dt.hour + 1) % 24
        end_str = start_dt.replace(hour=end_hour).strftime("%Y%m%dT%H%M00")
        title = quote_plus(f"HealthMate {self.visit_type}: {self.doctor.name}")
        details = quote_plus(
            f"Doctor: {self.doctor.name} ({self.doctor.specialty})\n"
            f"Fee: INR {self.fee_inr}\nMeeting ID: {self.meeting_id}"
        )
        location = quote_plus(self.doctor.hospital)
        return (
            f"https://calendar.google.com/calendar/render?action=TEMPLATE"
            f"&text={title}&dates={start_str}/{end_str}&details={details}&location={location}"
        )


class MedicineSchedule(models.Model):
    """User's daily medicine schedule and reminder sync state."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="medicines",
    )
    name = models.CharField(max_length=150)
    dose = models.CharField(max_length=80, default="Daily Dose")
    time_label = models.CharField(max_length=30, default="08:00 AM")
    instructions = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=30, default="Pending")
    taken = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    synced_to_calendar = models.BooleanField(default=False)
    google_event_id = models.CharField(max_length=160, blank=True, default="")
    source = models.CharField(max_length=30, default="manual")
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hm_medicines"
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"{self.name} ({self.time_label}) - {self.user.email}"


class WorkoutRoutine(models.Model):
    """User's daily fitness routines."""

    CATEGORY_CHOICES = [
        ("Cardio", "Cardio"),
        ("Strength", "Strength"),
        ("Walking", "Walking"),
        ("Mindfulness", "Mindfulness"),
        ("Custom", "Custom"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="workout_routines",
    )
    slug = models.CharField(max_length=60)
    title = models.CharField(max_length=150)
    category = models.CharField(max_length=40, choices=CATEGORY_CHOICES, default="Custom")
    duration_min = models.PositiveIntegerField(default=20)
    intensity = models.CharField(max_length=60, default="Medium Intensity")
    calories = models.PositiveIntegerField(default=120)
    illustration = models.CharField(max_length=30, default="strength")
    description = models.TextField(blank=True)
    completed = models.BooleanField(default=False)
    completed_at = models.CharField(max_length=30, default="Pending")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hm_workout_routines"
        ordering = ["id"]

    def __str__(self):
        return f"{self.title} ({self.user.email})"


# ─────────────────────────────────────────────────────────────────────────────
# DATA ISOLATION GUARANTEE
# ─────────────────────────────────────────────────────────────────────────────
# Every model above (UserProfile, Appointment, MedicineSchedule, WorkoutRoutine,
# WeeklyActivityLog, HealthReport, ChatMessage, Notification) has a ForeignKey
# or OneToOneField pointing to AUTH_USER_MODEL.
#
# In ALL views, every query filters by  user=request.user  so that:
#   • User A can NEVER see User B's appointments, medicines, reports, chats, etc.
#   • The Django session system handles authentication; passwords are hashed
#     using PBKDF2-SHA256 by default — never stored in plain text.
#   • get_object_or_404(Model, pk=pk, user=request.user) prevents URL-guessing
#     attacks where a user tries to access another user's record by ID.
# ─────────────────────────────────────────────────────────────────────────────

    @property
    def meta(self):
        if self.category == "Mindfulness":
            return f"{self.duration_min} min • Relaxation • Mindfulness"
        return f"{self.duration_min} min • {self.intensity} • {self.calories} kcal"

    @property
    def progress(self):
        return 100 if self.completed else 0


class WeeklyActivityLog(models.Model):
    """Per-day weekly activity minutes used for streak and goal progress."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="weekly_logs",
    )
    day_index = models.PositiveSmallIntegerField()
    day_label = models.CharField(max_length=10)
    minutes = models.PositiveIntegerField(default=0)
    done = models.BooleanField(default=False)

    class Meta:
        db_table = "hm_weekly_activity"
        unique_together = ("user", "day_index")
        ordering = ["day_index"]

    def __str__(self):
        return f"{self.user.email} {self.day_label}: {self.minutes}m"


class HealthReport(models.Model):
    """User's medical/diagnostic lab reports stored in MySQL."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reports",
    )
    slug = models.CharField(max_length=60)
    name = models.CharField(max_length=150)
    report_date = models.DateField()
    provider = models.CharField(max_length=120)
    status = models.CharField(max_length=40, default="Normal")
    summary = models.TextField()
    metrics_json = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hm_reports"
        unique_together = ("user", "slug")
        ordering = ["-report_date", "-id"]

    def __str__(self):
        return f"{self.name} ({self.user.email})"

    @property
    def date_display(self):
        return self.report_date.strftime("%d %b %Y")

    def to_pdf_dict(self):
        return {
            "id": self.slug,
            "name": self.name,
            "date": self.date_display,
            "provider": self.provider,
            "status": self.status,
            "summary": self.summary,
            "metrics": self.metrics_json or [],
        }


class ChatMessage(models.Model):
    """Persisted AI Health Bot conversation history per user."""

    ROLE_ASSISTANT = "assistant"
    ROLE_USER = "user"
    ROLE_CHOICES = [
        (ROLE_ASSISTANT, "Assistant"),
        (ROLE_USER, "User"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="chat_messages",
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    msg_type = models.CharField(max_length=40, default="text")
    text = models.TextField(blank=True)
    file_name = models.CharField(max_length=255, blank=True)
    file_size = models.CharField(max_length=40, blank=True)
    file_url = models.CharField(max_length=500, blank=True)
    file_preview = models.CharField(max_length=255, blank=True)
    payload_json = models.JSONField(default=dict)
    time_label = models.CharField(max_length=30, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hm_chat_messages"
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.user.email} [{self.role}:{self.msg_type}]"


class Notification(models.Model):
    """User notifications stored in MySQL."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    title = models.CharField(max_length=120)
    message = models.CharField(max_length=255)
    category = models.CharField(max_length=40, default="system")
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hm_notifications"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.title} ({self.user.email})"


# ─────────────────────────────────────────────────────────────────────────────
# DATA ISOLATION GUARANTEE
# ─────────────────────────────────────────────────────────────────────────────
# Every model above (UserProfile, Appointment, MedicineSchedule, WorkoutRoutine,
# WeeklyActivityLog, HealthReport, ChatMessage, Notification) has a ForeignKey
# or OneToOneField pointing to AUTH_USER_MODEL.
#
# In ALL views, every query filters by  user=request.user  so that:
#   • User A can NEVER see User B's appointments, medicines, reports, chats, etc.
#   • The Django session system handles authentication; passwords are hashed
#     using PBKDF2-SHA256 by default — never stored in plain text.
#   • get_object_or_404(Model, pk=pk, user=request.user) prevents URL-guessing
#     attacks where a user tries to access another user's record by ID.
# ─────────────────────────────────────────────────────────────────────────────
