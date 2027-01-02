from django.urls import path
from django.views.generic import RedirectView
from . import guest, views

urlpatterns = [
    path("favicon.ico", RedirectView.as_view(url="/static/images/favicon.svg", permanent=True), name="favicon"),
    # ── Authentication (Opening flow) ──────────────────────────────────────────
    path("login/guest/", guest.start_guest, name="guest_login"),
    path("login/", views.login_view, name="login"),
    path("register/", views.register_view, name="register"),
    path("forgot-password/", views.forgot_password_view, name="forgot_password"),
    path("reset-password/<uidb64>/<token>/", views.reset_password_view, name="reset_password"),
    path("logout/", views.logout_view, name="logout_view"),
    path("connect-google/", views.connect_google_view, name="connect_google"),
    path("auth/google/", views.google_oauth_login, name="google_oauth_login"),
    path("auth/google/callback/", views.google_oauth_callback, name="google_oauth_callback"),
    path("reminders/google/connect/", views.google_calendar_connect, name="google_calendar_connect"),
    path("reminders/google/callback/", views.google_calendar_callback, name="google_calendar_callback"),

    # ── Dashboard & Vitals & Medicines ─────────────────────────────────────────
    path("", views.dashboard, name="dashboard"),
    path("api/medicine-schedule/sync-calendar", views.manual_medicine_sync, name="manual_medicine_sync"),
    path("medicines/toggle/", views.toggle_medicine, name="toggle_medicine"),
    path("medicines/add/", views.add_medicine, name="add_medicine"),
    path("medicines/delete/", views.delete_medicine, name="delete_medicine"),
    path("vitals/update/", views.update_vitals, name="update_vitals"),
    path("calendar/toggle/", views.toggle_calendar, name="toggle_calendar"),
    path("notifications/read/", views.mark_notifications_read, name="mark_notifications_read"),

    # ── User Profile & Settings ───────────────────────────────────────────────
    path("profile/", views.profile_view, name="profile"),
    path("settings/", views.settings_view, name="settings"),

    # ── Custom Admin Dashboard Panel ──────────────────────────────────────────
    path("admin-panel/", views.admin_panel_view, name="admin_panel"),
    path("admin-panel/users/toggle/", views.admin_toggle_user_active, name="admin_toggle_user_active"),

    # ── Doctor Booking ──────────────────────────────────────────────────────────
    path("booking/", views.dr_booking, name="dr_booking"),
    path("booking/cancel/", views.cancel_booking, name="cancel_booking"),
    path("booking/<int:appointment_id>/ics/", views.appointment_ics, name="appointment_ics"),

    # ── AI Health Bot ───────────────────────────────────────────────────────────
    path("bot/", views.ai_bot, name="ai_bot"),
    path("bot/start/", views.start_bot, name="start_bot"),
    path("bot/parse-prescription/", views.parse_prescription, name="parse_prescription"),
    path("bot/prescription-entry/", views.prescription_entry_mode, name="prescription_entry_mode"),
    path("bot/manual-prescription/", views.confirm_manual_prescription, name="confirm_manual_prescription"),
    path("bot/sync-calendar/", views.sync_prescription_calendar, name="sync_prescription_calendar"),
    path("bot/retry-calendar-sync/", views.retry_prescription_sync, name="retry_prescription_sync"),
    path("bot/cancel-rx/", views.cancel_prescription_reminders, name="cancel_prescription_reminders"),
    path("bot/edit-rx/", views.edit_prescription, name="edit_prescription"),
    path("bot/reset/", views.reset_chat, name="reset_chat"),

    # ── Workout Plans ───────────────────────────────────────────────────────────
    path("workouts/", views.workout_plans, name="workout_plans"),
    path("workouts/toggle/", views.toggle_workout, name="toggle_workout"),
    path("workouts/add/", views.add_custom_workout, name="add_custom_workout"),
    path("workouts/delete/", views.delete_workout, name="delete_workout"),
    path("workouts/pdf/", views.workout_plans_pdf, name="workout_plans_pdf"),

    # ── Health Reports ──────────────────────────────────────────────────────────
    path("reports/", views.reports_view, name="reports"),
    path("reports/add/", views.add_report, name="add_report"),
    path("reports/delete/", views.delete_report, name="delete_report"),
    path("reports/<str:report_id>/pdf/", views.report_pdf, name="report_pdf"),
]
