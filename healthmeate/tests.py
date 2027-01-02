from datetime import timedelta
from io import BytesIO
import re
import tempfile
from unittest.mock import patch

import requests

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


RX_SAMPLE = [{"start_date": timezone.localdate().isoformat(), "name": "Test reminder", "dosage": "Test dose", "frequency": "OD", "timing_slots": ["09:00 AM"], "duration_days": 5}]


@override_settings(MEDIA_ROOT=_TEMP_MEDIA.name, GROQ_API_KEY="", GEMINI_API_KEY="", GOOGLE_VISION_API_KEY="")
class HealthMateAuthAndFlowTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        _TEMP_MEDIA.cleanup()

    def _register_user(self, full_name="Arjun Menon", email="arjun@example.com", password="Fern_72X"):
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
        reg_resp = self._register_user("Priya Nair", "priya@example.com")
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
        dup_resp = self._register_user("Priya Nair", "priya@example.com")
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

        new_password = "Orbit9#River"
        reset_resp = self.client.post(
            reset_path,
            {"password": new_password, "confirm_password": new_password},
            follow=True,
        )
        self.assertContains(reset_resp, "reset successfully")

        # Login with new password
        ok_login = self.client.post(
            reverse("login"),
            {"email": "priya@example.com", "password": new_password},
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

    def _chat(self, prompt):
        response = self.client.post(
            reverse("ai_bot"), {"prompt": prompt}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(response, 'class="msg-row user-row"', count=1)
        self.assertContains(response, 'class="msg-row bot-row"', count=1)
        return response

    def test_bot_rechecks_bookings_after_cancellation(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        doctor = Doctor.objects.get(slug="dr_priya")
        today = timezone.localdate()
        for days in (-1, 2):
            visit = Appointment.objects.create(
                user=user, doctor=doctor, appointment_date=today + timedelta(days=days),
                appointment_time="11:00",
            )
        self.assertContains(self._chat("Show my upcoming bookings"), doctor.name, count=1)
        self.client.post(reverse("cancel_booking"), {"appointment_id": visit.pk})
        for question in ("What about tomorrow?", "Upcoming bookings", "Upcoming Reminders & Schedule"):
            response = self._chat(question)
            self.assertContains(response, "no upcoming bookings")
            self.assertNotContains(response, doctor.name)

    def test_bot_day_followups_requery_after_hard_delete(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        tomorrow = timezone.localdate() + timedelta(days=1)
        doctor = Doctor.objects.get(slug="dr_priya")
        visit = Appointment.objects.create(
            user=user, doctor=doctor, appointment_date=tomorrow, appointment_time="10:30"
        )
        Appointment.objects.create(
            user=user, doctor=doctor, appointment_date=tomorrow + timedelta(days=1),
            appointment_time="14:00",
        )
        self.assertContains(self._chat("My bookings"), 'data-prompt="What about tomorrow?"')
        self._chat("What about tomorrow?")
        response = self._chat("What time?")
        self.assertContains(response, "10:30 AM")
        self.assertNotContains(response, "02:00 PM")
        visit.delete()
        self.assertContains(self._chat("How many?"), "0 upcoming bookings tomorrow")
        self.assertNotContains(self._chat("Show me the details"), doctor.name)
        response = self._chat("Upcoming bookings")
        self.assertNotContains(response, "10:30 AM")
        self.assertContains(response, "02:00 PM")

    def test_bot_cancel_only_targets_the_displayed_booking(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        doctor = Doctor.objects.get(slug="dr_priya")
        visit = Appointment.objects.create(
            user=user, doctor=doctor, appointment_date=timezone.localdate() + timedelta(days=1),
            appointment_time="10:30",
        )
        self._chat("Book or Manage Doctor Appointment")
        self.assertContains(self._chat("cancel it"), "has been cancelled")
        visit.refresh_from_db()
        self.assertEqual(visit.status, Appointment.STATUS_CANCELLED)
        self.assertNotContains(self._chat("When is the next one?"), doctor.name)
        self.assertNotContains(self._chat("My upcoming appointments"), doctor.name)

    def test_bot_rechecks_medicines_after_deletion(self):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")
        med = MedicineSchedule.objects.create(user=user, name="TestReminder")
        MedicineSchedule.objects.create(user=user, name="HiddenReminder", is_active=False)
        MedicineSchedule.objects.create(
            user=user, name="ExpiredReminder", end_date=timezone.localdate() - timedelta(days=1)
        )
        MedicineSchedule.objects.create(user=user, name="CancelledReminder", status="cancelled")
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, med.name)
        self.assertNotContains(dashboard, "CancelledReminder")
        self.assertNotContains(dashboard, "ExpiredReminder")
        self.assertNotContains(dashboard, "HiddenReminder")
        before = self._chat("Upcoming Reminders & Schedule")
        self.assertNotContains(before, "CancelledReminder")
        self.assertContains(before, med.name)
        self.assertNotContains(before, "HiddenReminder")
        self.assertNotContains(before, "ExpiredReminder")
        self.client.post(reverse("delete_medicine"), {"med_id": med.pk})
        self.assertFalse(MedicineSchedule.objects.filter(pk=med.pk).exists())
        self.assertNotContains(self._chat("What's still pending?"), med.name)
        self.assertNotContains(self._chat("My medicine schedule"), med.name)

    def _assessment(self, prompt="", symptoms=()):
        response = self.client.post(
            reverse("ai_bot"), {"prompt": prompt, "symptoms": symptoms},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        return response.json()

    def test_bot_keeps_symptom_context(self):
        self._register_user()
        page = self.client.get(reverse("ai_bot"))
        self.assertContains(page, "Local mode")
        self.assertContains(page, "General guidance only. For emergencies, seek immediate care.")
        self.assertContains(page, 'data-prompt="Symptom Assessment"')
        self.assertNotContains(page, "Check symptoms &amp; wellness")
        intro = self._assessment("Symptom Assessment")
        self.assertEqual(intro["choices"], [
            "Headache", "Body pain", "Fever", "Cough", "Sore throat", "Tiredness", "Vomiting",
            "Shortness of breath", "Chest pain", "Dizziness", "Joint or back pain", "Skin rash or itching",
            "Stomach pain", "Peeing more often", "Swollen arms or legs", "Unexplained weight loss",
            "Numbness or tingling",
        ])
        self.assertEqual(intro["html"].count('type="checkbox"'), 17)
        self.assertIn("Analyze Symptoms", intro["html"])
        result = self._assessment("A headache")
        self.assertEqual(result["symptoms"], ["Headache"])
        response = self._assessment("Two days, mild")
        self.assertEqual(response["symptoms"], ["Headache"])
        self.assertIn("not a diagnosis", response["reply"])
        self.assertIn("Two days, mild", response["html"])

    def test_assessment_routes_every_choice(self):
        self._register_user()
        choices = self._assessment("Symptom Assessment")["choices"]
        expected = [
            "Neurologist", "General Physician", "General Physician", "Pulmonologist", "ENT Specialist",
            "General Physician", "Gastroenterologist", "Pulmonologist", "Cardiologist", "Neurologist",
            "Orthopedic", "Dermatologist", "Gastroenterologist", "Urologist", "Internal Medicine",
            "Internal Medicine", "Neurologist",
        ]
        for symptom, specialty in zip(choices, expected, strict=True):
            with self.subTest(symptom=symptom):
                result = self._assessment(symptoms=[symptom])
                self.assertEqual(result["symptoms"], [symptom])
                self.assertEqual(result["recommended_specialty"], specialty)
                self.assertTrue(result["conditions"])
                doctor = Doctor.objects.get(pk=result["doctor"]["id"], status=Doctor.STATUS_AVAILABLE)
                available = Doctor.objects.filter(specialty=specialty, status=Doctor.STATUS_AVAILABLE).exists()
                self.assertEqual(doctor.specialty, specialty if available else "General Physician")
                self.assertIn(doctor.hospital, result["html"])
                self.assertIn(f"?doctor_id={doctor.slug}", result["html"])
                if symptom in ("Chest pain", "Shortness of breath"):
                    self.assertTrue(result["follow_up_only"])
                    self.assertLess(result["html"].index("emergency services"), result["html"].index("<details>"))

    def test_assessment_combined_and_typed_symptoms(self):
        self._register_user()
        self.assertEqual(self._assessment("joint pain")["doctor"]["slug"], "dr_rohan")
        session = self.client.session
        session["bot_state"] = {"topic": "assessment_result", "selected": ["Fatigue"]}
        session.save()
        self.assertEqual(self._assessment("Since yesterday")["symptoms"], ["Tiredness"])
        result = self._assessment(symptoms=["Tiredness", "Peeing more often"])
        self.assertEqual(result["recommended_specialty"], "Endocrinologist")
        self.assertIn("Diabetes", result["conditions"])
        for choices in (["Chest pain", "Shortness of breath"], ["Skin rash or itching", "Shortness of breath"]):
            result = self._assessment(symptoms=choices)
            self.assertTrue(result["urgent"])
            self.assertIsNone(result["doctor"])
            self.assertNotIn("Book Appointment with", result["html"])

    def test_booking_previews_three_doctors_and_filters_all_specialties(self):
        self._register_user()
        extra = Doctor.objects.create(slug="dr_test", name="Dr. Test", specialty="Pulmonologist",
                                      hospital="Test Clinic", location="Kochi", featured=False)
        response = self.client.get(reverse("dr_booking"))
        self.assertFalse(response.context["show_all"])
        self.assertEqual(len(response.context["doctors"]), Doctor.objects.count())
        self.assertContains(response, '<article class="doc-card">', count=3)
        self.assertContains(response, '<article class="doc-card" hidden>', count=Doctor.objects.count() - 3)
        self.assertContains(response, 'aria-controls="doctorList"')
        self.assertNotContains(response, 'class="spec-pill active"')
        self.assertContains(response, f'href="{reverse("dr_booking")}?view=all"')
        expanded = self.client.get(reverse("dr_booking"), {"view": "all"})
        self.assertContains(expanded, 'class="spec-pill active" aria-current="page"')
        self.assertContains(expanded, '<article class="doc-card">', count=Doctor.objects.count())
        self.assertNotContains(expanded, 'aria-controls="doctorList"')
        self.assertContains(response, 'data-doc-id="dr_rohan"')
        self.assertContains(response, '<option value="Pulmonologist"')
        self.assertEqual(self._assessment(symptoms=["Cough"])["doctor"]["id"], extra.pk)
        filtered = self.client.get(reverse("dr_booking"), {"specialty": extra.specialty})
        self.assertEqual(filtered.context["doctors"], [extra])
        self.assertContains(filtered, 'class="spec-pill active"', count=1)
        self.assertNotContains(filtered, 'aria-controls="doctorList"')
        self.assertContains(filtered, '<article class="doc-card">', count=1)

    def test_assessment_opens_recommended_doctor(self):
        self._register_user()
        self._assessment("Symptom Assessment")
        result = self._assessment("Since yesterday", ["Headache", "Nausea"])
        doctor = Doctor.objects.get(slug="dr_vikram")
        self.assertEqual(result["recommended_specialty"], "Neurologist")
        self.assertEqual(result["doctor"]["id"], doctor.pk)
        self.assertIn("Migraine", result["conditions"][0])
        disclaimer = (
            "This analysis is based solely on the symptoms provided and is not a diagnostic. "
            "If symptoms persist or worsen, please consult a healthcare professional directly."
        )
        self.assertLess(result["html"].index(disclaimer), result["html"].index("Recommended specialty"))
        self.assertIn("Book Appointment with " + doctor.name, result["html"])
        url = result["doctor"]["booking_url"]
        self.assertEqual(url, reverse("dr_booking") + "?doctor_id=" + doctor.slug)
        self.assertIn(f'href="{url}"', result["html"])
        page = self.client.get(url)
        self.assertEqual(page.context["selected_doctor"], doctor)
        self.assertContains(page, 'class="modal-backdrop open" id="bookModal"')
        self.assertContains(page, f'id="bookDoctorId" value="{doctor.slug}"')
        self.assertContains(page, f'id="bookDoctorName">{doctor.name}')
        self.assertFalse(Appointment.objects.exists())
        doctor.status = Doctor.STATUS_BUSY
        doctor.save(update_fields=["status"])
        self.assertIsNone(self.client.get(url).context["selected_doctor"])

    def test_assessment_fallback_and_no_available_doctors(self):
        self._register_user()
        self._assessment("Symptom Assessment")
        result = self._assessment("Persistent heartburn", ["Nausea"])
        self.assertEqual(result["recommended_specialty"], "Gastroenterologist")
        self.assertEqual(result["doctor"]["specialty"], "General Physician")
        self.assertTrue(result["doctor"]["fallback"])
        Doctor.objects.update(status=Doctor.STATUS_BUSY)
        result = self._assessment(symptoms=["Fatigue", "Body pain"])
        self.assertIsNone(result["doctor"])
        self.assertIn("No matching specialist", result["html"])
        self.assertNotIn("Book Appointment with", result["html"])

    def test_assessment_prioritizes_emergency_signs(self):
        self._register_user()
        result = self._assessment("Sudden severe headache and new weakness", ["Headache"])
        self.assertTrue(result["urgent"])
        self.assertIn("emergency services", result["red_flags"])
        self.assertIsNone(result["doctor"])
        self.assertNotIn("Book Appointment with", result["html"])
        invalid = self.client.post(reverse("ai_bot"), {"symptoms": ["Unknown"]})
        self.assertEqual(invalid.status_code, 400)

    @override_settings(GROQ_API_KEY="test-only", GROQ_CHAT_MODEL="test-chat")
    @patch("healthmeate.services.groq_api.requests.post")
    def test_groq_context_and_restart(self, post):
        self._register_user()
        post.return_value.json.return_value = {"choices": [{"message": {"content": "Tell me more."}}]}
        self.assertContains(self._chat("I need help winding down"), "Tell me more.")
        self._chat("Upcoming bookings")
        self._chat("Could you suggest another way to unwind?")
        args, kwargs = post.call_args
        self.assertEqual(post.call_count, 2)
        self.assertEqual(args[0], "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-only")
        self.assertEqual(kwargs["json"]["model"], "test-chat")
        self.assertIn("Chest pain → Cardiologist", kwargs["json"]["messages"][0]["content"])
        self.assertIn("Joint or back pain → Orthopedic", kwargs["json"]["messages"][0]["content"])
        turns = kwargs["json"]["messages"]
        self.assertEqual([m["role"] for m in turns], ["system", "user", "assistant", "user"])
        self.assertEqual(turns[1]["content"], "I need help winding down")
        self._chat("List available doctors")
        session = self.client.session
        session["pending_prescription_reminders"] = {"message_id": 99}
        session.save()
        response = self.client.post(reverse("start_bot"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("bot_state", self.client.session)
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.assertEqual(len(self.client.session["bot_chat_history"]), 1)
        self._chat("The second one")
        self.assertEqual(len(post.call_args.kwargs["json"]["messages"]), 2)
        self.client.post(reverse("ai_bot"), {"prompt": "start over"})
        self.assertNotIn("bot_state", self.client.session)
        self.assertEqual(len(self.client.session["bot_chat_history"]), 1)
        self.client.post(reverse("reset_chat"))
        self.assertNotIn("bot_chat_history", self.client.session)

    @override_settings(GROQ_API_KEY="test-only")
    @patch("healthmeate.services.groq_api.requests.post")
    def test_groq_failure_and_invalid_prescriptions(self, post):
        self._register_user()
        page = self.client.get(reverse("ai_bot"))
        self.assertContains(page, "Groq enabled")
        self.assertNotContains(page, "test-only")
        post.side_effect = requests.Timeout("private error")
        response = self._chat("Hello")
        self.assertNotContains(response, "private error")
        self.assertNotContains(response, "test-only")
        upload = SimpleUploadedFile("vitamin.png", b"invalid", content_type="image/png")
        response = self.client.post(reverse("parse_prescription"), {"prescription_file": upload}, follow=True)
        self.assertContains(response, "No reminders were added")
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.assertFalse(MedicineSchedule.objects.exists())

    @override_settings(GEMINI_API_KEY="test-only", GEMINI_VISION_MODEL="test-vision")
    @patch("healthmeate.services.gemini_api.requests.post")
    def test_gemini_vision(self, post):
        import json
        from PIL import Image
        self._register_user()
        image = BytesIO()
        Image.new("RGB", (32, 32)).save(image, "PNG")
        post.return_value.json.return_value = {"candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": json.dumps({"medicines": RX_SAMPLE})}]},
        }]}
        upload = SimpleUploadedFile("rx.png", image.getvalue(), content_type="image/png")
        response = self.client.post(reverse("parse_prescription"), {"prescription_file": upload},
                                    HTTP_ACCEPT="application/json")
        self.assertEqual(post.call_args.args[0],
                         "https://generativelanguage.googleapis.com/v1beta/models/test-vision:generateContent")
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "test-only")
        self.assertNotContains(response, "test-only")
        payload = post.call_args.kwargs["json"]
        config = payload["generationConfig"]
        self.assertEqual(config["responseMimeType"], "application/json")
        fields = config["responseJsonSchema"]["properties"]["medicines"]["items"]["required"]
        self.assertTrue({"name", "dosage", "frequency", "duration_days"}.issubset(fields))
        image_part = payload["contents"][0]["parts"][1]["inlineData"]
        self.assertEqual(image_part["mimeType"], "image/jpeg")
        self.assertTrue(image_part["data"])
        pending = self.client.session["pending_prescription_reminders"]
        self.assertEqual(response.json()["schedule"], pending["items"])
        self.assertEqual(pending["items"][0]["name"], "Test reminder")
        self.assertFalse(MedicineSchedule.objects.exists())

    @override_settings(GROQ_API_KEY="test-only")
    @patch("healthmeate.services.groq_api.requests.post")
    def test_doctor_followups_and_live_slot_confirmation(self, post):
        self._register_user()
        self.assertContains(self._chat("Which doctors are available?"), "Dr. Priya")
        self.assertContains(self._chat("Can I book one?"), "Which doctor should I check?")
        self.assertContains(self._chat("The second one"), "Dr. Priya")
        self.assertContains(self._chat("Check availability"), "Confirm booking")
        self.assertFalse(Appointment.objects.exists())
        offer = self.client.session["bot_state"]["data"]
        doctor = Doctor.objects.get(pk=offer["doctor_id"])
        other = User.objects.create_user(username="other")
        occupied = Appointment.objects.create(
            user=other, doctor=doctor, appointment_date=offer["date"], appointment_time=offer["time"],
        )
        self.assertContains(self._chat("Confirm booking"), "slot has changed")
        self.assertEqual(Appointment.objects.count(), 1)
        occupied.delete()
        self.assertContains(self._chat("Check availability"), "Confirm booking")
        self.assertContains(self._chat("Confirm booking"), "is confirmed")
        visit = Appointment.objects.get()
        self.assertEqual(visit.doctor, doctor)
        self.assertContains(self._chat("Upcoming bookings"), doctor.name)
        self.client.post(reverse("cancel_booking"), {"appointment_id": visit.pk})
        self.assertNotContains(self._chat("Upcoming bookings"), doctor.name)
        post.assert_not_called()

    @patch("healthmeate.services.gemini_api.read_prescription", return_value=RX_SAMPLE)
    def test_ai_bot_prompt_upload_edit_and_sync(self, read_prescription):
        self._register_user()
        user = User.objects.get(email="arjun@example.com")

        resp = self.client.post(reverse("ai_bot"), {"prompt": "I have a mild headache"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "headache")

        fake_rx = SimpleUploadedFile("vitamin_rx.png", b"fake-image-bytes", content_type="image/png")
        upload_resp = self.client.post(
            reverse("parse_prescription"),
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
            reverse("parse_prescription"),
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

        # Typed replies must never save a prescription.
        for text in ("Yes", "Confirm", "Confirm reminders", "Confirm & Set Reminders"):
            self.client.post(reverse("ai_bot"), {"prompt": text})
            self.assertFalse(MedicineSchedule.objects.filter(user=user).exists())
        sync_resp = self.client.post(
            reverse("sync_prescription_calendar"),
            {"message_id": updated_rx["id"], "preview_id": updated_rx["payload_json"]["preview_id"]},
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

    @patch("healthmeate.services.gemini_api.read_prescription", return_value=RX_SAMPLE)
    def test_ai_bot_prescription_confirm_syncs_google_calendar(self, read_prescription):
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
        self.client.post(reverse("parse_prescription"), {"prompt": "Extract", "prescription_file": fake_rx}, follow=True)
        self.assertFalse(MedicineSchedule.objects.filter(user=user, source="prescription").exists())

        with patch("healthmeate.services.google_calendar._get_calendar_service", return_value=fake_service):
            card = self.client.session["bot_chat_history"][-1]
            resp = self.client.post(reverse("sync_prescription_calendar"), {
                "message_id": card["id"], "preview_id": card["payload_json"]["preview_id"],
            }, follow=True)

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
        self.assertNotContains(prof_resp, "{#")
        self.assertNotContains(prof_resp, "#}")
        self.assertNotContains(prof_resp, "═══")
        prof_html = prof_resp.content.decode()
        self.assertIn('id="tab-personal" class="profile-section active"', prof_html)
        for tab in ("medical", "emergency", "appointments", "security"):
            self.assertIn(f'id="tab-{tab}" class="profile-section" role="tabpanel" aria-labelledby="tab-btn-{tab}" aria-hidden="true" hidden', prof_html)

        # Redirect from /profile without trailing slash resolves cleanly to /profile/
        redirect_resp = self.client.get("/profile", follow=False)
        self.assertEqual(redirect_resp.status_code, 301)
        self.assertTrue(redirect_resp.url.endswith("/profile/"))

        settings_resp = self.client.get(reverse("settings"))
        self.assertEqual(settings_resp.status_code, 200)
        self.assertContains(settings_resp, "Authorize Google Calendar")
        self.assertNotContains(settings_resp, "View Medical Summary")
        self.assertContains(settings_resp, f'<a href="{reverse("profile")}" class="btn-stone">More Settings</a>')
        for redundant_input in ('name="current_password"', 'name="new_password"', 'name="full_name"', 'name="emergency_contact_name"'):
            self.assertNotContains(settings_resp, redundant_input)

        # Verify shared sidebar structure and active-state highlighting across routes
        sidebar_routes = [
            ("dashboard", reverse("dashboard")),
            ("dr_booking", reverse("dr_booking")),
            ("ai_bot", reverse("ai_bot")),
            ("workout_plans", reverse("workout_plans")),
            ("reports", reverse("reports")),
        ]
        for route_name, active_href in sidebar_routes:
            with self.subTest(route=route_name):
                r = self.client.get(reverse(route_name))
                self.assertEqual(r.status_code, 200)
                html = r.content.decode()
                self.assertNotIn("View Medical Summary", html)
                self.assertIn(f'<a href="{active_href}" class="nav-link active" aria-current="page">', html)
                self.assertEqual(html.count('class="nav-link active" aria-current="page"'), 1)
                for label in ("Dashboard", "Dr Booking", "AI Health Bot", "Workout Plans", "Reports", "Logout"):
                    self.assertIn(f"<span>{label}</span>", html)
                self.assertNotIn("<span>Settings</span>", html)
                profile_panel = html.split('id="profilePanel"', 1)[1].split("</div>", 2)[1]
                self.assertIn(f'<a href="{reverse("settings")}" class="dropdown-link">Settings</a>', profile_panel)

        for route_name in ("settings", "profile"):
            with self.subTest(route=route_name):
                r = self.client.get(reverse(route_name))
                self.assertEqual(r.status_code, 200)
                html = r.content.decode()
                self.assertNotIn("<span>Settings</span>", html)
                profile_panel = html.split('id="profilePanel"', 1)[1].split("</div>", 2)[1]
                self.assertIn(f'<a href="{reverse("settings")}" class="dropdown-link">Settings</a>', profile_panel)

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
        self._register_user("User One", "one@example.com")
        user_one = User.objects.get(email="one@example.com")
        self.client.post(
            reverse("add_medicine"),
            {"name": "Vitamin D", "dose": "Morning", "time_label": "08:00 AM"},
        )
        med_one = MedicineSchedule.objects.filter(user=user_one).first()
        self.assertIsNotNone(med_one)
        self.client.get(reverse("logout_view"))

        self._register_user("User Two", "two@example.com")
        resp = self.client.post(reverse("toggle_medicine"), {"med_id": med_one.id})
        self.assertEqual(resp.status_code, 404)

    def test_theme_controls_across_layouts(self):
        def check_theme(response, status=200):
            self.assertContains(response, 'js/theme.js', count=1, status_code=status)
            self.assertContains(response, 'css/theme.css', count=1, status_code=status)
            self.assertContains(response, 'id="themeToggle"', count=1, status_code=status)
            self.assertLess(response.content.index(b'js/theme.js'), response.content.index(b'<body'))

        check_theme(self.client.get(reverse("login")))
        with self.settings(DEBUG=False, ALLOWED_HOSTS=["*"]):
            check_theme(self.client.get("/theme-missing-page/"), 404)
        self._register_user()
        for page in ("dashboard", "dr_booking", "ai_bot", "workout_plans", "reports", "profile", "settings"):
            response = self.client.get(reverse(page))
            check_theme(response)
            self.assertContains(response, 'id="themeSystem"', count=1)
            html = response.content.decode()
            self.assertLess(html.index('id="themeToggle"'), html.index('id="notifToggle"'))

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
            self.assertIn('href="tel:+911234567890">+91 12345 67890</a>', html)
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
            self.assertIn('href="tel:+911234567890">+91 12345 67890</a>', html)
            self.assertIn('href="mailto:support@healthmate.app"', html)
            self.assertIn(current_year, html)
            self.assertNotIn('href="#"', html)

        with self.settings(DEBUG=False, ALLOWED_HOSTS=["*"]):
            r404 = self.client.get("/definitely-missing-page-404/")
            self.assertEqual(r404.status_code, 404)
            self.assertContains(r404, "Page Not Found", status_code=404)
            self.assertContains(r404, 'href="tel:+911234567890">+91 12345 67890</a>', status_code=404)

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

    def test_register_csrf_across_origins_and_proxy(self):
        from django.test import Client

        # Enforce real Django CSRF checks across hosts/proxies
        c = Client(enforce_csrf_checks=True, HTTP_HOST="localhost:8000")
        get_resp = c.get(reverse("register"))
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn("csrftoken", get_resp.cookies)
        self.assertIn("no-store", get_resp.get("Cache-Control", ""))
        match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', get_resp.content.decode())
        self.assertIsNotNone(match)
        token = match.group(1)

        # Trusted HTTPS tunnel origin (e.g., DevTunnels) without X-Forwarded-Proto
        tunnel_resp = c.post(
            reverse("register"),
            {
                "full_name": "Tunnel User",
                "email": "tunnel@example.com",
                "password": "Fern_72X",
                "csrfmiddlewaretoken": token,
            },
            HTTP_ORIGIN="https://my-app-8000.inc1.devtunnels.ms",
            HTTP_HOST="my-app-8000.inc1.devtunnels.ms",
        )
        self.assertEqual(tunnel_resp.status_code, 302)

        # Custom HTTPS proxy host with X-Forwarded-Proto
        c2 = Client(enforce_csrf_checks=True, HTTP_HOST="custom.example.com")
        g2 = c2.get(reverse("register"), HTTP_X_FORWARDED_PROTO="https")
        tok2 = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', g2.content.decode()).group(1)
        proxy_resp = c2.post(
            reverse("register"),
            {
                "full_name": "Proxy User",
                "email": "proxy@example.com",
                "password": "Fern_72X",
                "csrfmiddlewaretoken": tok2,
            },
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_ORIGIN="https://custom.example.com",
        )
        self.assertEqual(proxy_resp.status_code, 302)
