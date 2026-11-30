from datetime import timedelta
import re

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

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

User = get_user_model()


class HealthMateAuthAndFlowTests(TestCase):
    def _register_user(self, full_name="Arjun Menon", email="arjun@example.com", password="password123"):
        return self.client.post(
            reverse("register"),
            {"full_name": full_name, "email": email, "password": password},
            follow=True,
        )

    def test_opening_page_redirects_anonymous_to_login(self):
        for name in ["dashboard", "dr_booking", "ai_bot", "workout_plans", "reports"]:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, f"Expected redirect to login for {name}")
            self.assertIn(reverse("login"), resp.url)

    def test_auth_pages_render_200(self):
        login_resp = self.client.get(reverse("login"))
        self.assertEqual(login_resp.status_code, 200)
        self.assertContains(login_resp, "Welcome Back!")

        reg_resp = self.client.get(reverse("register"))
        self.assertEqual(reg_resp.status_code, 200)
        self.assertContains(reg_resp, "Create Account")

        forgot_resp = self.client.get(reverse("forgot_password"))
        self.assertEqual(forgot_resp.status_code, 200)
        self.assertContains(forgot_resp, "Reset Password")

    def test_register_login_logout_and_password_reset(self):
        reg_resp = self._register_user("Priya Nair", "priya@example.com", "secret123")
        self.assertEqual(reg_resp.status_code, 200)
        self.assertContains(reg_resp, "Connect Google Account")
        dash_resp = self.client.get(reverse("dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, "Welcome back, Priya")
        self.assertContains(dash_resp, "No upcoming appointments scheduled")
        self.assertContains(dash_resp, "No medicines scheduled for today")
        self.assertContains(dash_resp, "No medical reports uploaded yet")
        self.assertTrue(User.objects.filter(email="priya@example.com").exists())
        self.assertTrue(UserProfile.objects.filter(full_name="Priya Nair").exists())
        self.assertTrue(Doctor.objects.exists())

        # Duplicate registration rejected
        self.client.get(reverse("logout_view"))
        dup_resp = self._register_user("Priya Nair", "priya@example.com", "secret123")
        self.assertContains(dup_resp, "already exists")

        # Invalid password rejected
        bad_login = self.client.post(
            reverse("login"),
            {"email": "priya@example.com", "password": "wrongpassword"},
            follow=True,
        )
        self.assertContains(bad_login, "Invalid email address or password")

        # Forgot & reset password flow
        with self.settings(DEBUG=True):
            forgot_resp = self.client.post(
                reverse("forgot_password"),
                {"email": "priya@example.com"},
            )
            self.assertEqual(forgot_resp.status_code, 200)
            match = re.search(r"(/reset-password/[^\"']+)", forgot_resp.content.decode())
            self.assertIsNotNone(match)
            reset_path = match.group(1)

        reset_resp = self.client.post(
            reset_path,
            {"password": "newpassword123", "confirm_password": "newpassword123"},
            follow=True,
        )
        self.assertContains(reset_resp, "reset successfully")

        # Login with new password
        ok_login = self.client.post(
            reverse("login"),
            {"email": "priya@example.com", "password": "newpassword123"},
            follow=True,
        )
        self.assertEqual(ok_login.status_code, 200)
        self.assertContains(ok_login, "Welcome back, Priya")

    def test_dashboard_medicines_and_vitals_persist(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        self.assertFalse(MedicineSchedule.objects.filter(user=user).exists())

        # Add medicine
        self.client.post(
            reverse("add_medicine"),
            {"name": "Zinc 50mg", "dose": "Night Dose", "time_label": "09:30 PM"},
        )
        med = MedicineSchedule.objects.filter(user=user, name="Zinc 50mg").first()
        self.assertIsNotNone(med)
        self.assertFalse(med.taken)

        resp = self.client.post(reverse("toggle_medicine"), {"med_id": med.id}, follow=True)
        self.assertEqual(resp.status_code, 200)
        med.refresh_from_db()
        self.assertTrue(med.taken)
        self.assertEqual(med.status, "Taken")

        # Update vitals
        self.client.post(
            reverse("update_vitals"),
            {"heart_rate": "68", "steps": "8000", "step_goal": "10000", "sleep_hours": "8.0"},
        )
        profile = UserProfile.objects.get(user=user)
        self.assertEqual(profile.heart_rate, 68)
        self.assertEqual(profile.steps_percent, "80%")

    def test_dr_booking_filter_book_ics_and_cancel(self):
        self._register_user()
        resp = self.client.get(reverse("dr_booking"), {"specialty": "Cardiologist"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Dr. Priya")
        self.assertContains(resp, "₹800")

        future_date = (timezone.localdate() + timedelta(days=3)).strftime("%Y-%m-%d")
        past_date = (timezone.localdate() - timedelta(days=2)).strftime("%Y-%m-%d")

        # Reject past date
        past_resp = self.client.post(
            reverse("dr_booking"),
            {"doctor_id": "dr_priya", "date": past_date, "time": "11:00", "visit_type": "Video Consult"},
            follow=True,
        )
        self.assertContains(past_resp, "cannot be in the past")

        # Valid future booking
        post_resp = self.client.post(
            reverse("dr_booking"),
            {"doctor_id": "dr_priya", "date": future_date, "time": "11:00", "visit_type": "Video Consult"},
            follow=True,
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertContains(post_resp, "Dr. Priya")
        self.assertContains(post_resp, "₹800")

        user = User.objects.get(email="arjun@example.com")
        appt = Appointment.objects.filter(user=user, doctor__slug="dr_priya", status="Scheduled").first()
        self.assertIsNotNone(appt)

        ics_resp = self.client.get(reverse("appointment_ics", kwargs={"appointment_id": appt.id}))
        self.assertEqual(ics_resp.status_code, 200)
        self.assertIn("text/calendar", ics_resp["Content-Type"])

        self.client.post(reverse("cancel_booking"), {"appointment_id": appt.id})
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_CANCELLED)

    def test_ai_bot_prompt_upload_edit_and_sync(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")

        resp = self.client.post(reverse("ai_bot"), {"prompt": "I have a mild headache"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "headache")

        fake_rx = SimpleUploadedFile("vitamin_rx.png", b"fake-image-bytes", content_type="image/png")
        upload_resp = self.client.post(
            reverse("ai_bot"),
            {"prompt": "Extract schedule", "prescription_file": fake_rx},
            follow=True,
        )
        self.assertEqual(upload_resp.status_code, 200)
        self.assertContains(upload_resp, "vitamin_rx.png")

        rx_msg = ChatMessage.objects.filter(user=user, msg_type="extracted_schedule").order_by("-id").first()
        self.assertIsNotNone(rx_msg)

        # Edit extracted prescription
        self.client.post(
            reverse("edit_prescription"),
            {
                "message_id": rx_msg.id,
                "med_name": ["Calcium 500mg"],
                "med_dose": ["Afternoon Dose"],
                "med_time": ["01:00 PM"],
                "med_instructions": ["1 Tab after lunch"],
            },
        )
        rx_msg.refresh_from_db()
        self.assertEqual(rx_msg.payload_json["items"][0]["name"], "Calcium 500mg")

        # Sync to MedicineSchedule
        sync_resp = self.client.post(
            reverse("sync_prescription_calendar"),
            {"message_id": rx_msg.id},
            follow=True,
        )
        self.assertEqual(sync_resp.status_code, 200)
        self.assertContains(sync_resp, "Synced to Google Calendar")
        self.assertTrue(MedicineSchedule.objects.filter(user=user, name="Calcium 500mg").exists())

    def test_workout_toggle_updates_weekly_log_and_pdfs(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        self.assertFalse(WorkoutRoutine.objects.filter(user=user).exists())

        add_resp = self.client.post(
            reverse("add_custom_workout"),
            {"title": "Evening Stretch", "category": "Custom", "duration_min": "15", "description": "Light stretch"},
            follow=True,
        )
        self.assertEqual(add_resp.status_code, 200)
        self.assertContains(add_resp, "Evening Stretch")

        pending_routine = WorkoutRoutine.objects.filter(user=user, completed=False).first()
        self.assertIsNotNone(pending_routine)

        today_idx = timezone.localdate().weekday()
        before_mins = WeeklyActivityLog.objects.get(user=user, day_index=today_idx).minutes

        self.client.post(reverse("toggle_workout"), {"routine_id": pending_routine.id})
        after_mins = WeeklyActivityLog.objects.get(user=user, day_index=today_idx).minutes
        self.assertEqual(after_mins, before_mins + pending_routine.duration_min)

        workout_pdf = self.client.get(reverse("workout_plans_pdf"))
        self.assertEqual(workout_pdf.status_code, 200)
        self.assertEqual(workout_pdf["Content-Type"], "application/pdf")

        # Add a report and download its PDF
        self.client.post(
            reverse("add_report"),
            {"name": "Blood Test", "provider": "City Lab", "status": "Normal", "summary": "All normal."},
        )
        rep = HealthReport.objects.filter(user=user, name="Blood Test").first()
        self.assertIsNotNone(rep)
        report_pdf = self.client.get(reverse("report_pdf", kwargs={"report_id": rep.slug}))
        self.assertEqual(report_pdf.status_code, 200)
        self.assertEqual(report_pdf["Content-Type"], "application/pdf")

    def test_user_data_isolation(self):
        self._register_user("User One", "one@example.com", "pass1234")
        user_one = User.objects.get(email="one@example.com")
        self.client.post(
            reverse("add_medicine"),
            {"name": "Vitamin D", "dose": "Morning", "time_label": "08:00 AM"},
        )
        med_one = MedicineSchedule.objects.filter(user=user_one).first()
        self.assertIsNotNone(med_one)
        self.client.get(reverse("logout_view"))

        self._register_user("User Two", "two@example.com", "pass1234")
        resp = self.client.post(reverse("toggle_medicine"), {"med_id": med_one.id})
        self.assertEqual(resp.status_code, 404)
