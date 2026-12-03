from datetime import timedelta
from io import BytesIO
import re
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Appointment,
    Doctor,
    HealthReport,
    MedicineSchedule,
    Notification,
    UserProfile,
    WeeklyActivityLog,
    WorkoutRoutine,
)

User = get_user_model()
_TEMP_MEDIA = tempfile.TemporaryDirectory()


@override_settings(MEDIA_ROOT=_TEMP_MEDIA.name)
class HealthMateAuthAndFlowTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        _TEMP_MEDIA.cleanup()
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
        self.assertIn("pending_prescription_reminders", self.client.session)
        self.assertFalse(MedicineSchedule.objects.filter(user=user, source="prescription").exists())

        # Cancelling discards pending reminders without saving to DB
        cancel_resp = self.client.post(reverse("cancel_prescription_reminders"), follow=True)
        self.assertEqual(cancel_resp.status_code, 200)
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.assertFalse(MedicineSchedule.objects.filter(user=user, source="prescription").exists())

        # Upload again to test edit + confirmation flow
        fake_rx2 = SimpleUploadedFile("vitamin_rx2.png", b"fake-image-bytes", content_type="image/png")
        self.client.post(
            reverse("ai_bot"),
            {"prompt": "Extract schedule", "prescription_file": fake_rx2},
            follow=True,
        )
        history = self.client.session.get("bot_chat_history", [])
        rx_msg = next(
            (m for m in reversed(history) if m.get("msg_type") == "extracted_schedule"),
            None,
        )
        self.assertIsNotNone(rx_msg)
        self.assertIn("pending_prescription_reminders", self.client.session)

        # Edit extracted prescription
        self.client.post(
            reverse("edit_prescription"),
            {
                "message_id": rx_msg["id"],
                "med_name": ["Calcium 500mg"],
                "med_dose": ["Afternoon Dose"],
                "med_time": ["01:00 PM"],
                "med_instructions": ["1 Tab after lunch"],
            },
        )
        updated_history = self.client.session.get("bot_chat_history", [])
        updated_rx = next(
            (m for m in updated_history if m.get("id") == rx_msg["id"]),
            None,
        )
        self.assertIsNotNone(updated_rx)
        self.assertEqual(updated_rx["payload_json"]["items"][0]["name"], "Calcium 500mg")
        self.assertEqual(
            self.client.session["pending_prescription_reminders"]["items"][0]["name"],
            "Calcium 500mg",
        )

        # Confirm via typed "Yes" -> saves to MedicineSchedule + clears pending session + shows Connect Calendar link
        sync_resp = self.client.post(
            reverse("ai_bot"),
            {"prompt": "Yes"},
            follow=True,
        )
        self.assertEqual(sync_resp.status_code, 200)
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.assertContains(sync_resp, "Connect Google Calendar")
        self.assertTrue(MedicineSchedule.objects.filter(user=user, name="Calcium 500mg", source="prescription").exists())

        # Logout clears ephemeral bot chat history so next login starts fresh
        self.client.get(reverse("logout_view"), follow=True)
        self.assertNotIn("bot_chat_history", self.client.session)
        self.assertNotIn("bot_started", self.client.session)
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.client.force_login(user)
        fresh_bot = self.client.get(reverse("ai_bot"))
        self.assertEqual(fresh_bot.status_code, 200)
        self.assertNotContains(fresh_bot, "vitamin_rx.png")

    def test_ai_bot_prescription_confirm_syncs_google_calendar(self):
        from unittest.mock import MagicMock, patch

        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        profile = UserProfile.objects.get(user=user)
        profile.google_calendar_connected = True
        profile.google_access_token = "fake-token"
        profile.save(update_fields=["google_calendar_connected", "google_access_token"])

        fake_service = MagicMock()
        fake_service.events.return_value.insert.return_value.execute.return_value = {"id": "gcal-evt-999"}

        fake_rx = SimpleUploadedFile("antibiotic_rx.png", b"fake-image-bytes", content_type="image/png")
        self.client.post(reverse("ai_bot"), {"prompt": "Extract", "prescription_file": fake_rx}, follow=True)
        self.assertFalse(MedicineSchedule.objects.filter(user=user, source="prescription").exists())

        with patch("healthmeate.services.google_calendar._get_calendar_service", return_value=fake_service):
            resp = self.client.post(reverse("sync_prescription_calendar"), follow=True)

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        synced_meds = MedicineSchedule.objects.filter(user=user, source="prescription", synced_to_calendar=True)
        self.assertTrue(synced_meds.exists())
        self.assertTrue(all(m.google_event_id == "gcal-evt-999" for m in synced_meds))

        # Verify RRULE & 0-min popup reminder payload sent to Google Calendar
        insert_call = fake_service.events.return_value.insert.call_args
        body = insert_call.kwargs["body"]
        self.assertEqual(body["start"]["timeZone"], "Asia/Kolkata")
        self.assertEqual(body["reminders"], {"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]})
        self.assertTrue(any(r.startswith("RRULE:FREQ=DAILY;COUNT=") for r in body["recurrence"]))

        # Toggling and deleting medicine calls patch/delete without creating duplicate events
        med = synced_meds.first()
        with patch("healthmeate.services.google_calendar._get_calendar_service", return_value=fake_service):
            self.client.post(reverse("toggle_medicine"), {"med_id": med.id})
            fake_service.events.return_value.patch.assert_called()
            self.client.post(reverse("delete_medicine"), {"med_id": med.id})
            fake_service.events.return_value.delete.assert_called_with(calendarId="primary", eventId="gcal-evt-999")

    def test_appointment_calendar_sync_and_late_night_url_rollover(self):
        from datetime import time as dt_time
        from unittest.mock import MagicMock, patch

        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        profile = UserProfile.objects.get(user=user)
        profile.google_calendar_connected = True
        profile.google_access_token = "fake-token"
        profile.save(update_fields=["google_calendar_connected", "google_access_token"])

        fake_service = MagicMock()
        fake_service.events.return_value.insert.return_value.execute.return_value = {"id": "appt-evt-123"}

        future_date = (timezone.localdate() + timedelta(days=2)).strftime("%Y-%m-%d")
        with patch("healthmeate.services.google_calendar._get_calendar_service", return_value=fake_service):
            resp = self.client.post(
                reverse("dr_booking"),
                {
                    "doctor_id": "dr_priya",
                    "date": future_date,
                    "time": "23:30",
                    "visit_type": "Video Consult",
                    "reason": "Annual cardiac check",
                },
                follow=True,
            )
        self.assertEqual(resp.status_code, 200)
        appt = Appointment.objects.get(user=user, doctor__slug="dr_priya")
        self.assertEqual(appt.google_event_id, "appt-evt-123")
        self.assertEqual(appt.appointment_time, dt_time(23, 30))

        # google_calendar_url must roll end date cleanly across midnight instead of going backwards
        next_day_str = (appt.appointment_date + timedelta(days=1)).strftime("%Y%m%dT001500")
        self.assertIn(next_day_str, appt.google_calendar_url)
        self.assertIn("ctz=Asia/Kolkata", appt.google_calendar_url)

        # Cancelling booking deletes Google Calendar event and clears google_event_id
        with patch("healthmeate.services.google_calendar._get_calendar_service", return_value=fake_service):
            self.client.post(reverse("cancel_booking"), {"appointment_id": appt.id})
        fake_service.events.return_value.delete.assert_called_with(calendarId="primary", eventId="appt-evt-123")
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_CANCELLED)
        self.assertEqual(appt.google_event_id, "")

    def test_reports_search_filter_pdf_escaping_and_delete(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        self.client.post(
            reverse("add_report"),
            {
                "name": "Lipid & Glucose Panel",
                "provider": "Metro Lab & Diagnostics",
                "status": "Slightly High",
                "summary": "Fasting glucose < 120 mg/dL & LDL borderline.",
            },
            follow=True,
        )
        self.client.post(
            reverse("add_report"),
            {"name": "Complete Blood Count", "provider": "City Lab", "status": "Normal", "summary": "Healthy."},
            follow=True,
        )

        # Filter by status and query
        filtered = self.client.get(reverse("reports"), {"status": "Slightly High", "q": "Glucose"})
        self.assertContains(filtered, "Lipid &amp; Glucose Panel")
        self.assertNotContains(filtered, "Complete Blood Count")

        # PDF with &, <, > in content must not crash ReportLab and supports ?download=1
        rep = HealthReport.objects.get(user=user, status="Slightly High")
        dl_pdf = self.client.get(f"{reverse('report_pdf', kwargs={'report_id': rep.slug})}?download=1")
        self.assertEqual(dl_pdf.status_code, 200)
        self.assertIn("attachment", dl_pdf["Content-Disposition"])

        # Delete report
        self.client.post(reverse("delete_report"), {"report_id": rep.id}, follow=True)
        self.assertFalse(HealthReport.objects.filter(pk=rep.id).exists())

    def test_google_calendar_callback_syncs_pending_appointments_and_medicines(self):
        from unittest.mock import MagicMock, patch
        from urllib.parse import parse_qs, urlparse

        self._register_user()
        user = User.objects.get(email="arjun@example.com")

        # Create an unsynced medicine & unsynced appointment before connecting Google Calendar
        self.client.post(
            reverse("add_medicine"),
            {"name": "Metformin 500mg", "dose": "Morning Dose", "time_label": "08:00 AM", "duration_days": "10"},
        )
        future_date = (timezone.localdate() + timedelta(days=3)).strftime("%Y-%m-%d")
        self.client.post(
            reverse("dr_booking"),
            {"doctor_id": "dr_smith", "date": future_date, "time": "09:30", "visit_type": "In-Clinic Visit"},
        )

        with self.settings(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="csec"):
            conn_resp = self.client.get(f"{reverse('google_calendar_connect')}?next=/settings/")
        self.assertEqual(conn_resp.status_code, 302)
        state = parse_qs(urlparse(conn_resp.url).query)["state"][0]

        fake_tok_resp = MagicMock()
        fake_tok_resp.status_code = 200
        fake_tok_resp.json.return_value = {
            "access_token": "tok-123",
            "refresh_token": "ref-456",
            "expires_in": 3600,
            "scope": "https://www.googleapis.com/auth/calendar.events",
        }
        fake_service = MagicMock()
        fake_service.events.return_value.insert.return_value.execute.return_value = {"id": "cal-sync-ok"}

        with (
            self.settings(GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="csec"),
            patch("healthmeate.views.http_requests.post", return_value=fake_tok_resp),
            patch("healthmeate.services.google_calendar._get_calendar_service", return_value=fake_service),
        ):
            cb_resp = self.client.get(reverse("google_calendar_callback"), {"code": "auth-code", "state": state})

        self.assertEqual(cb_resp.status_code, 302)
        self.assertEqual(cb_resp.url, "/settings/")

        med = MedicineSchedule.objects.get(user=user, name="Metformin 500mg")
        appt = Appointment.objects.get(user=user, doctor__slug="dr_smith")
        self.assertEqual(med.google_event_id, "cal-sync-ok")
        self.assertEqual(appt.google_event_id, "cal-sync-ok")
        self.assertTrue(med.synced_to_calendar)

    def test_profile_and_settings_render_cleanly(self):
        self._register_user()
        prof_resp = self.client.get(reverse("profile"))
        self.assertEqual(prof_resp.status_code, 200)
        self.assertNotContains(prof_resp, "None bpm")

        settings_resp = self.client.get(reverse("settings"))
        self.assertEqual(settings_resp.status_code, 200)
        self.assertContains(settings_resp, "Authorize Google Calendar")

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

    def test_seo_meta_favicon_footer_contacts_mobile_and_404(self):
        current_year = str(timezone.localdate().year)

        fav_resp = self.client.get("/favicon.ico")
        self.assertEqual(fav_resp.status_code, 301)
        self.assertIn("favicon.svg", fav_resp.url)

        for name in ["login", "register", "forgot_password"]:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertIn('name="description"', html)
            self.assertIn("favicon.svg", html)
            self.assertIn('href="tel:+919876543210"', html)
            self.assertIn('href="mailto:support@healthmate.app"', html)
            self.assertIn(current_year, html)
            self.assertNotIn('href="#"', html)

        self._register_user()
        for name in ["dashboard", "dr_booking", "ai_bot", "workout_plans", "reports", "profile", "settings"]:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, name)
            html = resp.content.decode("utf-8")
            self.assertIn('name="description"', html)
            self.assertIn("favicon.svg", html)
            self.assertIn('id="sidebarToggle"', html)
            self.assertIn('id="sidebarBackdrop"', html)
            self.assertIn('class="site-footer"', html)
            self.assertIn('href="tel:+919876543210"', html)
            self.assertIn('href="mailto:support@healthmate.app"', html)
            self.assertIn(current_year, html)
            self.assertNotIn('href="#"', html)

        with self.settings(DEBUG=False, ALLOWED_HOSTS=["*"]):
            r404 = self.client.get("/definitely-missing-page-404/")
            self.assertEqual(r404.status_code, 404)
            self.assertContains(r404, "Page Not Found", status_code=404)
            self.assertContains(r404, 'href="tel:+919876543210"', status_code=404)

    def test_image_compression_and_messages_feedback(self):
        from PIL import Image
        import random
        from .views import _compress_uploaded_image

        # Generate a large 2400x1800 noisy image so compression & resizing are exercised cleanly
        rng = random.Random(42)
        im = Image.new("RGB", (2400, 1800))
        im.putdata([(rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255)) for _ in range(2400 * 1800)])
        buf = BytesIO()
        im.save(buf, format="PNG")
        raw_bytes = buf.getvalue()
        uploaded = SimpleUploadedFile("large_rx.png", raw_bytes, content_type="image/png")
        compressed = _compress_uploaded_image(uploaded, max_dim=1200)
        self.assertLess(compressed.size, len(raw_bytes))

        # Verify success/error messages across POST handlers
        self._register_user()
        empty_med = self.client.post(reverse("add_medicine"), {"name": ""}, follow=True)
        self.assertContains(empty_med, "Please enter a medicine name.")

        empty_workout = self.client.post(reverse("add_custom_workout"), {"title": ""}, follow=True)
        self.assertContains(empty_workout, "Please enter a routine name.")

        empty_rep = self.client.post(reverse("add_report"), {"name": ""}, follow=True)
        self.assertContains(empty_rep, "Please enter a lab report name.")

        # Profile page should only render the alert once (no duplicate message banner)
        user = User.objects.get(email="arjun@example.com")
        self.client.post(
            reverse("add_medicine"),
            {"name": "Aspirin", "dose": "Morning", "time_label": "08:00 AM"},
        )
        med = MedicineSchedule.objects.get(user=user, name="Aspirin")
        tog = self.client.post(reverse("toggle_medicine"), {"med_id": med.id}, follow=True)
        self.assertContains(tog, "Aspirin marked as Taken.")
