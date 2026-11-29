from django.contrib import admin

from .models import (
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


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("full_name", "user", "heart_rate", "steps", "google_calendar_connected")


@admin.register(Doctor)
class DoctorAdmin(admin.ModelAdmin):
    list_display = ("name", "specialty", "location", "status", "fee_inr", "featured")
    list_filter = ("specialty", "status", "location", "featured")
    search_fields = ("name", "specialty", "hospital")


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = ("user", "doctor", "appointment_date", "appointment_time", "visit_type", "status")
    list_filter = ("status", "visit_type")


@admin.register(MedicineSchedule)
class MedicineScheduleAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "dose", "time_label", "status", "taken", "synced_to_calendar")
    list_filter = ("taken", "synced_to_calendar", "source")


@admin.register(WorkoutRoutine)
class WorkoutRoutineAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "category", "duration_min", "completed", "completed_at")
    list_filter = ("category", "completed")


@admin.register(WeeklyActivityLog)
class WeeklyActivityLogAdmin(admin.ModelAdmin):
    list_display = ("user", "day_label", "minutes", "done")


@admin.register(HealthReport)
class HealthReportAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "report_date", "provider", "status")
    list_filter = ("status",)


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "msg_type", "time_label", "created_at")
    list_filter = ("role", "msg_type")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "category", "is_read", "created_at")
    list_filter = ("category", "is_read")
