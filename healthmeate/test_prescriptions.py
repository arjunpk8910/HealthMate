import json
import re
from datetime import timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .models import MedicineSchedule, Notification
from .services.health_bot import _normalize_prescription_entries
from .services.health_data import active_medicines

SAMPLE = {
    "start_date": timezone.localdate().isoformat(),
    "name": "Sample A", "dosage": "Test dose", "frequency": "BD",
    "duration_days": 3, "timing_slots": ["9:00 am", "21:00"], "unclear": False,
}


@override_settings(GEMINI_API_KEY="test-only", GROQ_API_KEY="")
class PrescriptionTests(TestCase):
    def setUp(self):
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        settings = self.settings(MEDIA_ROOT=media.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.user = get_user_model().objects.create_user(username="tester")
        self.client.force_login(self.user)

    def post_image(self):
        image = BytesIO()
        Image.new("RGB", (32, 32)).save(image, "PNG")
        file = SimpleUploadedFile("test.png", image.getvalue(), content_type="image/png")
        return self.client.post(reverse("parse_prescription"), {"prescription_file": file},
                                HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def upload(self, entries):
        with patch("healthmeate.services.gemini_api._generate") as complete:
            complete.return_value = entries if isinstance(entries, str) else json.dumps({"medicines": entries})
            return self.post_image()

    @patch("healthmeate.views.generate_health_reply")
    @patch("healthmeate.views.sync_medicine_event")
    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    def test_scanner_is_separate_from_text_chat(self, tokens, sync, chat):
        endpoint = reverse("parse_prescription")
        page = self.client.get(reverse("ai_bot"))
        self.assertContains(page, f'action="{endpoint}" enctype="multipart/form-data" id="prescriptionForm"')
        self.assertEqual(self.client.get(endpoint).status_code, 405)
        self.assertEqual(self.client.post(endpoint, {"prompt": "Hello"}).status_code, 400)
        misplaced = self.client.post(reverse("ai_bot"), {
            "prompt": "Scan", "prescription_file": SimpleUploadedFile("rx.png", b"data"),
        })
        self.assertEqual(misplaced.status_code, 400)
        response = self.upload([dict(SAMPLE, timing_slots=[])])
        data = response.json()
        self.assertEqual(data["status"], "pending")
        self.assertEqual([m["time_label"] for m in data["schedule"]], ["08:00 AM", "08:00 PM"])
        self.assertIn("Edit Details", data["html"])
        self.assertIn(">Confirm</button>", data["html"])
        self.assertFalse(MedicineSchedule.objects.exists())
        chat.assert_not_called()
        sync.assert_not_called()
        self.confirm()
        self.assertEqual(sync.call_count, 2)

    def confirmation_fields(self):
        page = self.client.get(reverse("ai_bot")).content.decode()
        button = re.search(r'name="preview_id" value="([^"]+)">Confirm</button>', page)
        self.assertIsNotNone(button)
        pending = self.client.session["pending_prescription_reminders"]
        return {"message_id": pending["message_id"], "preview_id": button[1]}

    def confirm(self):
        return self.client.post(reverse("sync_prescription_calendar"), self.confirmation_fields(), follow=True)

    @patch("healthmeate.services.gemini_api.requests.post")
    def test_vision_unavailable_or_truncated_does_not_save(self, post):
        post.return_value.json.return_value = {"candidates": [{
            "finishReason": "MAX_TOKENS",
            "content": {"parts": [{"text": json.dumps({"medicines": [SAMPLE]})}]},
        }]}
        for error in (None, requests.Timeout("private"), requests.HTTPError("private")):
            with self.subTest(error=type(error).__name__):
                post.side_effect = error
                response = self.post_image()
                self.assertEqual(response.json()["status"], "failed")
                self.assertEqual(response.json()["schedule"], [])
                self.assertNotContains(response, "private")
                self.assertNotContains(response, "test-only")
                self.assertNotIn("pending_prescription_reminders", self.client.session)
                self.assertFalse(MedicineSchedule.objects.exists())

    @override_settings(GEMINI_API_KEY="", GROQ_API_KEY="chat-only")
    @patch("healthmeate.services.gemini_api.requests.post")
    def test_missing_key_never_sends_image_to_another_provider(self, post):
        response = self.post_image()
        self.assertEqual(response.json()["status"], "failed")
        post.assert_not_called()

    def test_invalid_or_duplicate_json_fields_never_activate(self):
        document = json.dumps({"medicines": [SAMPLE]})
        for raw in (document[:-1], document.replace('"dosage":', '"dosage": "Other", "dosage":')):
            self.assertContains(self.upload(raw), "No reminders were added")
            self.assertFalse(MedicineSchedule.objects.exists())

    def test_daypart_in_slot_list(self):
        self.upload([dict(SAMPLE, frequency=None, timing_slots=["Morning", "Night"])])
        self.confirm()
        reminders = MedicineSchedule.objects.filter(uses_default_time=True)
        self.assertEqual(list(reminders.values_list("time_label", flat=True)), ["08:00 AM", "08:00 PM"])

    def test_preview_confirm_and_repeat(self):
        entries = [
            SAMPLE,
            dict(SAMPLE, name="Sample B", frequency="O.D.", timing_slots=["15:00"]),
            dict(SAMPLE, name="Sample C", frequency="tid", timing_slots=["07:00", "12:00", "17:00"]),
        ]
        for before in (0, 6):
            response = self.upload(entries)
            self.assertContains(response, "No reminders saved yet")
            data = response.json()
            self.assertEqual(data["status"], "pending")
            self.assertEqual(len(data["schedule"]), 6)
            self.assertIn(">Confirm</button>", data["html"])
            self.assertIn("Test dose • BD • 09:00 AM", data["html"])
            self.assertEqual(data["html"].count('class="msg-row bot-row"'), 1)
            self.assertEqual(MedicineSchedule.objects.count(), before)
            self.assertContains(self.confirm(), "Reminders active")
            self.assertNotIn("pending_prescription_reminders", self.client.session)
            self.assertEqual(MedicineSchedule.objects.count(), 6)
        today = timezone.localdate()
        active = active_medicines(self.user, today)
        self.assertEqual(active.count(), 6)
        self.assertEqual(list(active.filter(name="Sample A").values_list("time_label", flat=True)),
                         ["09:00 AM", "09:00 PM"])
        self.assertEqual(active_medicines(self.user, today + timedelta(days=2)).count(), 6)
        self.assertFalse(active_medicines(self.user, today + timedelta(days=3)).exists())

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_only_confirmation_syncs_each_alarm_once(self, service, tokens):
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.return_value = {"id": "event"}
        self.upload([dict(SAMPLE, timing_slots=[])])
        service.assert_not_called()
        self.assertFalse(Notification.objects.filter(category="medicine").exists())
        self.assertFalse(MedicineSchedule.objects.exists())
        self.confirm()
        self.upload([dict(SAMPLE, timing_slots=[])])
        self.confirm()
        self.assertEqual(insert.call_count, 2)
        for call in insert.call_args_list:
            self.assertIn("default reminder time", call.kwargs["body"]["summary"])
            self.assertEqual(call.kwargs["body"]["recurrence"], ["RRULE:FREQ=DAILY;COUNT=3"])

    def test_default_alerts_activate_and_are_labeled(self):
        expected = {
            "O.D.": ["08:00 AM"], "bd": ["08:00 AM", "08:00 PM"],
            "TID": ["08:00 AM", "02:00 PM", "08:00 PM"],
            "morning": ["08:00 AM"], "night": ["08:00 PM"],
            "morning / night": ["08:00 AM", "08:00 PM"],
        }
        entries = [dict(SAMPLE, name=f"Sample {i}", frequency=f, timing_slots=[])
                   for i, f in enumerate(expected)]
        response = self.upload(entries)
        self.assertContains(response, "Default reminder time")
        self.assertFalse(MedicineSchedule.objects.exists())
        self.client.post(reverse("ai_bot"), {"prompt": "Confirm reminders"})
        self.assertFalse(MedicineSchedule.objects.exists())
        self.confirm()
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        for i, clocks in enumerate(expected.values()):
            meds = active_medicines(self.user, timezone.localdate()).filter(
                name=f"Sample {i}", uses_default_time=True)
            self.assertEqual(list(meds.values_list("time_label", flat=True)), clocks)
        self.assertContains(self.client.get(reverse("dashboard")), "default reminder time")

    def test_qualified_frequencies_default_only_when_clocks_are_absent(self):
        entries = [
            dict(SAMPLE, name="Example A", frequency="OD (morning)", timing_slots=[]),
            dict(SAMPLE, name="Example B", frequency="B.D. (morning/night)", timing_slots=[]),
            dict(SAMPLE, name="Example C", frequency="TID (morning, afternoon, night)", timing_slots=[]),
            dict(SAMPLE, name="Example D", frequency="OD - night", timing_slots=None),
            dict(SAMPLE, name="Example E", frequency="BD (morning and night)"),
        ]
        data = self.upload(entries).json()
        self.assertEqual(data["status"], "pending")
        self.assertEqual([row["time_label"] for row in data["schedule"]], [
            "08:00 AM", "08:00 AM", "08:00 PM", "08:00 AM", "02:00 PM", "08:00 PM",
            "08:00 PM", "09:00 AM", "09:00 PM",
        ])
        self.assertEqual([row["uses_default_time"] for row in data["schedule"]], [True]*7 + [False]*2)
        self.assertFalse(MedicineSchedule.objects.exists())

    def test_qualified_frequencies_reject_conflicts_and_ambiguity(self):
        for changes in [
            {"frequency": "BD (morning)"},
            {"frequency": "OD (night)", "instructions": "morning"},
            {"frequency": "OD (morning)", "dosage": "eye drops"},
            {"frequency": "OD (morning)", "unclear": True},
            {"frequency": "OD (as needed)"},
        ]:
            with self.subTest(changes=changes):
                self.assertEqual(_normalize_prescription_entries([dict(SAMPLE, timing_slots=[], **changes)]), [])

    def test_date_and_timing_required(self):
        page = self.client.get(reverse("ai_bot"))
        self.assertContains(page, "Check the start date and times")
        for changes in ({"start_date": "2027-02-30"},
                        {"frequency": None, "timing_slots": []},
                        {"timing_slots": [], "instructions": "every 12 hours"}):
            response = self.upload([dict(SAMPLE, **changes)])
            self.assertContains(response, "No reminders were added")
            self.assertFalse(MedicineSchedule.objects.exists())
            self.assertNotIn("pending_prescription_reminders", self.client.session)

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.views.sync_medicine_event", return_value=True)
    def test_three_field_extraction_waits_for_dates_and_confirmation(self, sync, tokens):
        data = {"medications": [{"medication_name": "Example", "dose": "Test dose", "frequency": "BD"}]}
        response = self.upload("```JSON\n" + json.dumps(data) + "\n```")
        self.assertContains(response, "Missing start date, duration")
        self.assertContains(response, "08:00 AM")
        self.assertContains(response, "08:00 PM")
        self.assertNotIn('name="preview_id"', response.json()["html"])
        self.client.post(reverse("sync_prescription_calendar"), {"message_id": response.json()["message_id"]})
        self.assertFalse(MedicineSchedule.objects.exists())
        sync.assert_not_called()
        pending = self.client.session["pending_prescription_reminders"]
        self.client.post(reverse("edit_prescription"), {
            "message_id": pending["message_id"], "med_name": ["Example"] * 2,
            "med_dose": ["Test dose"] * 2, "med_time": ["08:00 AM", "08:00 PM"],
            "med_start": [timezone.localdate().isoformat()] * 2, "med_duration": ["4"] * 2,
        })
        self.assertFalse(MedicineSchedule.objects.exists())
        sync.assert_not_called()
        self.confirm()
        self.assertEqual(MedicineSchedule.objects.filter(is_active=True).count(), 2)
        self.assertEqual(sync.call_count, 2)

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_calendar_outage_keeps_confirmed_reminders(self, service, tokens):
        service.return_value.events.return_value.insert.return_value.execute.side_effect = TimeoutError()
        self.upload([SAMPLE])
        service.assert_not_called()
        response = self.confirm()
        self.assertContains(response, "Your local reminders are saved")
        self.assertEqual(MedicineSchedule.objects.filter(is_active=True, synced_to_calendar=False).count(), 2)
        self.assertNotIn("pending_prescription_reminders", self.client.session)

    def test_incomplete_vision_responses_fail_cleanly(self):
        for value in ("null", '{"medicines":[5]}', '{"medicines": [', '{"medicines":[{"name":"\\ud800"}]}'):
            self.assertContains(self.upload(value), "No reminders were added")
            self.assertFalse(MedicineSchedule.objects.exists())

    @patch("healthmeate.views.FileSystemStorage.save", side_effect=OSError())
    def test_storage_error_returns_retry_message(self, save):
        response = self.upload([SAMPLE])
        self.assertContains(response, "Please try again", status_code=503)
        self.assertFalse(MedicineSchedule.objects.exists())

    def test_explicit_clock_and_daypart_precedence(self):
        self.upload([dict(SAMPLE, frequency="OD", timing_slots=["17:25"]),
                     dict(SAMPLE, name="Other", frequency="OD", instructions="at night", timing_slots=None)])
        self.confirm()
        self.assertFalse(MedicineSchedule.objects.get(time_label="05:25 PM").uses_default_time)
        self.assertTrue(MedicineSchedule.objects.get(time_label="08:00 PM").uses_default_time)

    def test_partial_times_require_edit_even_on_typed_confirmation(self):
        response = self.upload([dict(SAMPLE, timing_slots=["09:00"])])
        self.assertContains(response, "Time required")
        pending = self.client.session["pending_prescription_reminders"]
        self.assertEqual(len(pending["items"]), 2)
        self.client.post(reverse("ai_bot"), {"prompt": "Yes"})
        self.assertFalse(MedicineSchedule.objects.exists())
        self.client.post(reverse("edit_prescription"), {
            "message_id": pending["message_id"], "med_name": ["Sample A"] * 2,
            "med_dose": ["Test dose"] * 2, "med_time": ["09:00", "21:00"],
        })
        self.assertFalse(MedicineSchedule.objects.exists())
        self.confirm()
        self.assertEqual(MedicineSchedule.objects.count(), 2)

    @patch("healthmeate.services.groq_api.chat", return_value="Another question?")
    @patch("healthmeate.views.sync_medicine_event")
    def test_stale_confirmation_unrelated_yes_and_cancel_never_save(self, sync, chat):
        self.upload([SAMPLE])
        old = self.confirmation_fields()
        self.upload([dict(SAMPLE, name="Replacement", timing_slots=[])])
        self.client.post(reverse("sync_prescription_calendar"), old)
        self.client.post(reverse("ai_bot"), {"prompt": "OK"})
        self.client.post(reverse("ai_bot"), {"prompt": "Yes"})
        self.assertIn("pending_prescription_reminders", self.client.session)
        self.client.post(reverse("cancel_prescription_reminders"))
        self.client.post(reverse("sync_prescription_calendar"))
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.assertFalse(MedicineSchedule.objects.exists())
        sync.assert_not_called()

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.views.sync_medicine_event", return_value=True)
    def test_only_latest_button_can_confirm(self, sync, tokens):
        self.upload([SAMPLE])
        old = self.confirmation_fields()
        self.client.post(reverse("edit_prescription"), {
            "message_id": old["message_id"], "med_name": ["Edited"] * 2,
            "med_dose": ["Test dose"] * 2, "med_time": ["09:00", "21:00"],
        })
        for fields in (old, {}, {"message_id": old["message_id"]}):
            self.client.post(reverse("sync_prescription_calendar"), fields)
        self.client.post(reverse("ai_bot"), {"prompt": "Yes"})
        self.assertFalse(MedicineSchedule.objects.exists())
        sync.assert_not_called()
        current = self.confirmation_fields()
        self.assertNotEqual(current, old)
        for _ in range(2):
            self.client.post(reverse("sync_prescription_calendar"), current)
        self.assertEqual(MedicineSchedule.objects.filter(name="Edited").count(), 2)
        self.assertEqual(sync.call_count, 2)

    def test_conflicting_manual_reminder_rolls_back_entire_upload(self):
        manual = MedicineSchedule.objects.create(user=self.user, name="Sample A", dose="Original")
        self.upload([dict(SAMPLE, name="Sample B"), SAMPLE])
        self.assertContains(self.confirm(), "overlaps")
        self.assertEqual(MedicineSchedule.objects.count(), 1)
        manual.refresh_from_db()
        self.assertEqual(manual.dose, "Original")

    def test_unsafe_or_inconsistent_data_rejects_whole_document(self):
        self.assertEqual(_normalize_prescription_entries([SAMPLE, SAMPLE]), [])
        for change in ({"frequency": "PRN"}, {"duration_days": 0}, {"dosage": None},
                       {"unclear": True}, {"timing_slots": ["09:00", "9 AM"]},
                       {"timing_slots": ["25:00"]}, {"timing_slots": ["9:1 AM"]}, {"frequency": "OD"},
                       {"frequency": "OD", "dosage": "eye drops", "timing_slots": ["09:00"]}):
            with self.subTest(change=change):
                self.assertEqual(_normalize_prescription_entries([SAMPLE, dict(SAMPLE, name="Other", **change)]), [])
