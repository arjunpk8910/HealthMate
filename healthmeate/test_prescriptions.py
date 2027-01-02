import html as html_lib
import json
import re
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .models import MedicineSchedule, Notification
from .services.health_bot import _normalize_prescription_entries, normalize_prescription_schedule
from .services.health_data import active_medicines

SAMPLE = {
    "start_date": timezone.localdate().isoformat(),
    "name": "Sample A", "dosage": "Test dose", "frequency": "BD",
    "duration_days": 3, "timing_slots": ["9:00 am", "21:00"], "unclear": False,
}


@override_settings(GEMINI_API_KEY="test-only", GOOGLE_VISION_API_KEY="", GROQ_API_KEY="")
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

    def test_failed_rescan_preserves_the_previous_editable_preview(self):
        self.upload([SAMPLE])
        previous = self.confirmation_fields()
        with self.assertLogs("healthmeate.services.gemini_api", level="WARNING"):
            failed = self.upload('{"medicines": [').json()
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["schedule"], [])
        self.assertEqual(self.confirmation_fields(), previous)
        self.assertFalse(MedicineSchedule.objects.exists())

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
            "TID": ["08:00 AM", "01:00 PM", "08:00 PM"],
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

    def test_written_and_spaced_frequencies_with_dayparts(self):
        for frequency, times in [
            ("Once daily (morning)", ["08:00 AM"]),
            ("Twice daily (morning and night)", ["08:00 AM", "08:00 PM"]),
            ("T.I.D. (morning, afternoon, and night)", ["08:00 AM", "02:00 PM", "08:00 PM"]),
            ("O. D. (morning)", ["08:00 AM"]),
            ("OD at night", ["08:00 PM"]),
            ("Once a day in the morning", ["08:00 AM"]),
        ]:
            with self.subTest(frequency=frequency):
                data = self.upload([dict(SAMPLE, frequency=frequency, timing_slots=[])]).json()
                self.assertEqual([r["time_label"] for r in data["schedule"]], times)
                self.assertTrue(all(r["uses_default_time"] for r in data["schedule"]))
        self.assertFalse(MedicineSchedule.objects.exists())

    def test_qualified_frequencies_reject_conflicts_and_ambiguity(self):
        for changes in [
            {"frequency": "BD (morning)"},
            {"frequency": "Twice daily (night)"},
            {"frequency": "OD at night if needed"},
            {"frequency": "Once daily (morning or night)"},
            {"frequency": "OD (night)", "instructions": "morning"},
            {"frequency": "OD (morning)", "dosage": "eye drops"},
            {"frequency": "OD (morning)", "unclear": True},
            {"frequency": "OD (as needed)"},
        ]:
            with self.subTest(changes=changes):
                self.assertEqual(_normalize_prescription_entries([dict(SAMPLE, timing_slots=[], **changes)]), [])

    def test_missing_or_invalid_date_and_timing_apply_strict_fallbacks(self):
        page = self.client.get(reverse("ai_bot"))
        self.assertContains(page, "Check the start date and times")
        today_iso = timezone.localdate().isoformat()
        for changes, expected_timings in (
            ({"start_date": "2027-02-30"}, ["09:00", "21:00"]),
            ({"frequency": None, "timing_slots": []}, ["08:00", "20:00"]),
            ({"timing_slots": [], "instructions": "every 12 hours"}, ["08:00", "20:00"]),
        ):
            with self.subTest(changes=changes):
                data = self.upload([dict(SAMPLE, **changes)]).json()
                self.assertEqual(data["status"], "pending")
                self.assertEqual(len(data["schedule"]), 2)
                first = data["schedule"][0]
                self.assertEqual(first["frequency_per_day"], 2)
                self.assertEqual(first["timings"], expected_timings)
                self.assertEqual(first["start_date"], today_iso)
                self.assertEqual(first["timezone"], "Asia/Kolkata")
                self.assertFalse(MedicineSchedule.objects.exists())

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.views.sync_medicine_event", return_value=True)
    def test_three_field_extraction_applies_defaults_and_waits_for_confirmation(self, sync, tokens):
        data = {"medications": [{"medication_name": "Example", "dose": "Test dose", "frequency": "BD"}]}
        response = self.upload("```JSON\n" + json.dumps(data) + "\n```")
        payload = response.json()
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(payload["schedule"][0]["duration_days"], 7)
        self.assertEqual(payload["schedule"][0]["frequency_per_day"], 2)
        self.assertEqual(payload["schedule"][0]["timings"], ["08:00", "20:00"])
        self.assertEqual(payload["schedule"][0]["start_date"], timezone.localdate().isoformat())
        self.assertEqual(payload["schedule"][0]["timezone"], "Asia/Kolkata")
        self.assertContains(response, "08:00 AM")
        self.assertContains(response, "08:00 PM")
        self.assertContains(response, "Default reminder time")
        self.assertIn('name="preview_id"', payload["html"])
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

    def test_partial_times_use_complete_review_preset(self):
        response = self.upload([dict(SAMPLE, timing_slots=["09:00"])])
        data = response.json()
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["schedule"][0]["timings"], ["08:00", "20:00"])
        self.assertTrue(data["schedule"][0]["uses_default_time"])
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

    def test_extraction_failure_renders_updated_manual_form_without_od_bd_tid(self):
        response = self.upload("null")
        data = response.json()
        self.assertEqual(data["status"], "failed")
        self.assertTrue(data["manual_required"])
        expected_msg = (
            "We're sorry — we couldn't read your prescription automatically. "
            "Please double-check the image quality or enter your medicine details below "
            "so we can set up your reminders."
        )
        self.assertEqual(data["error"], expected_msg)
        html = data["html"]
        unescaped_html = html_lib.unescape(html)
        self.assertIn(expected_msg, unescaped_html)
        for label in (
            "Medicine Name",
            "Dosage Strength &amp; Form",
            "When to Take It",
            "Meal Timing",
            "Number of Days (Treatment Duration)",
            "Extra Doctor Instructions (Optional Notes)",
        ):
            self.assertIn(label, html)
        for meal in ("Before Meal", "After Meal", "With Meal", "Any Time"):
            self.assertIn(meal, html)
        for preset, times in (
            ("Morning", "08:00"),
            ("Noon", "13:00"),
            ("Night", "21:00"),
            ("Morning &amp; Noon", "08:00,13:00"),
            ("Noon &amp; Night", "13:00,21:00"),
            ("Morning &amp; Night", "08:00,21:00"),
            ("Morning, Noon, Night", "08:00,13:00,21:00"),
        ):
            self.assertIn(f'data-times="{times}"', html)
            self.assertIn(f">{preset}</button>", html)
        for legacy in (">OD<", ">BD<", ">TID<", "OD ·", "BD ·", "TID ·"):
            self.assertNotIn(legacy, html)

    def _manual_context(self):
        self.upload("null")
        history = self.client.session["bot_chat_history"]
        msg = history[-1]
        return str(msg["id"]), msg["manual"]["token"]

    def test_manual_form_all_seven_presets_and_meal_timing_save(self):
        today = timezone.localdate()
        presets = [
            ("Morning", ["08:00"], ["08:00 AM"], "Before Meal"),
            ("Noon", ["13:00"], ["01:00 PM"], "With Meal"),
            ("Night", ["21:00"], ["09:00 PM"], "After Meal"),
            ("Morning & Noon", ["08:00", "13:00"], ["08:00 AM", "01:00 PM"], "Before Meal"),
            ("Noon & Night", ["13:00", "21:00"], ["01:00 PM", "09:00 PM"], "After Meal"),
            ("Morning & Night", ["08:00", "21:00"], ["08:00 AM", "09:00 PM"], "With Meal"),
            ("Morning, Noon, Night", ["08:00", "13:00", "21:00"], ["08:00 AM", "01:00 PM", "09:00 PM"], "Any Time"),
        ]
        for idx, (preset, raw_times, expected_labels, meal) in enumerate(presets):
            with self.subTest(preset=preset):
                msg_id, token = self._manual_context()
                med_name = f"Amoxicillin {idx}"
                resp = self.client.post(reverse("confirm_manual_prescription"), {
                    "message_id": msg_id,
                    "manual_token": token,
                    "name": med_name,
                    "dosage": "500 mg Tablet",
                    "frequency": preset,
                    "meal_timing": meal,
                    "duration_days": "5",
                    "start_date": today.isoformat(),
                    "instructions": "Finish full course",
                    "time_0": raw_times,
                })
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"redirect": reverse("ai_bot")})
                self.assertFalse(MedicineSchedule.objects.filter(name=med_name).exists())
                self.confirm()
                saved = MedicineSchedule.objects.filter(user=self.user, name=med_name)
                self.assertEqual(list(saved.values_list("time_label", flat=True)), expected_labels)
                self.assertTrue(all(m.instructions == f"{meal} · Finish full course" for m in saved))
                self.assertTrue(all(m.end_date == today + timedelta(days=4) for m in saved))
                self.assertTrue(all(not m.uses_default_time for m in saved))

    def test_manual_form_server_validation_rejects_invalid_inputs(self):
        today_iso = timezone.localdate().isoformat()
        msg_id, token = self._manual_context()
        base = {
            "message_id": msg_id,
            "manual_token": token,
            "name": "Amoxicillin",
            "dosage": "500 mg Tablet",
            "frequency": "Morning & Night",
            "meal_timing": "After Meal",
            "duration_days": "5",
            "start_date": today_iso,
            "instructions": "",
            "time_0": ["08:00", "21:00"],
        }
        invalid_cases = [
            {"name": ""},
            {"dosage": ""},
            {"frequency": ""},
            {"duration_days": "0"},
            {"duration_days": "-1"},
            {"duration_days": "91"},
            {"time_0": ["08:00"]},
            {"time_0": ["08:00", "08:00"]},
            {"meal_timing": "Midnight Snack"},
            {"instructions": "Only if fever"},
        ]
        for overrides in invalid_cases:
            with self.subTest(overrides=overrides):
                payload = {**base, **overrides}
                resp = self.client.post(reverse("confirm_manual_prescription"), payload)
                self.assertEqual(resp.status_code, 400)
                self.assertIn("error", resp.json())
                self.assertFalse(MedicineSchedule.objects.exists())

    def test_partial_gemini_scan_maps_to_english_preset_in_manual_form(self):
        from django.template.loader import render_to_string
        from .services.health_bot import manual_schedule_rows

        items = _normalize_prescription_entries([
            {"name": "Example", "dosage": "500 mg Tablet", "frequency": "BD"},
        ])
        rendered = render_to_string("healthmeate/manual_prescription.html", {
            "item": {"id": 1, "file_name": "test.png", "manual": {
                "token": "tok", "rows": manual_schedule_rows(items),
            }},
        })
        html = html_lib.unescape(rendered)
        self.assertIn('data-frequency="Morning & Night" data-times="08:00,21:00" aria-pressed="true"', html)

    def test_manual_form_multiple_medications_and_token_reuse(self):
        today_iso = timezone.localdate().isoformat()
        msg_id, token = self._manual_context()
        resp = self.client.post(reverse("confirm_manual_prescription"), {
            "message_id": msg_id,
            "manual_token": token,
            "name": ["Amoxicillin", "Paracetamol"],
            "dosage": ["500 mg Capsule", "650 mg Tablet"],
            "frequency": ["Morning & Night", "Morning, Noon, Night"],
            "meal_timing": ["After Meal", "With Meal"],
            "duration_days": ["5", "3"],
            "start_date": [today_iso, today_iso],
            "instructions": ["", ""],
            "time_0": ["08:00", "21:00"],
            "time_1": ["08:00", "13:00", "21:00"],
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(MedicineSchedule.objects.exists())
        self.confirm()
        self.assertEqual(MedicineSchedule.objects.filter(user=self.user, name="Amoxicillin").count(), 2)
        self.assertEqual(MedicineSchedule.objects.filter(user=self.user, name="Paracetamol").count(), 3)
        # Re-submitting with the same token is rejected with 409.
        replay = self.client.post(reverse("confirm_manual_prescription"), {
            "message_id": msg_id,
            "manual_token": token,
            "name": "Amoxicillin",
            "dosage": "500 mg Capsule",
            "frequency": "Morning",
            "meal_timing": "After Meal",
            "duration_days": "5",
            "start_date": today_iso,
            "instructions": "",
            "time_0": ["08:00"],
        })
        self.assertEqual(replay.status_code, 409)

    @patch("healthmeate.services.gemini_api.requests.post")
    def test_vision_unavailable_shows_graceful_apology_and_manual_form(self, post):
        post.side_effect = requests.Timeout("secret-backend-trace")
        response = self.post_image()
        data = response.json()
        self.assertEqual(data["status"], "failed")
        self.assertTrue(data["manual_required"])
        self.assertIn("technical hiccup while reading that prescription", data["error"])
        self.assertNotIn("secret-backend-trace", data["error"])
        self.assertIn("Enter Medicine Details", data["html"])

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.views.sync_medicine_event", return_value=True)
    def test_legacy_auto_confirm_never_bypasses_review(self, sync, tokens):
        from .models import UserProfile

        profile, _ = UserProfile.objects.get_or_create(user=self.user, defaults={"full_name": "Tester"})
        profile.auto_confirm_prescriptions = True
        profile.save(update_fields=["auto_confirm_prescriptions"])

        # Fallback-filled scan must still pause for user review even with auto-confirm enabled.
        partial = self.upload(json.dumps({"medications": [
            {"medication_name": "FallbackMed", "dose": "500 mg", "frequency": "BD"},
        ]}))
        p_data = partial.json()
        self.assertEqual(p_data["status"], "pending")
        self.assertTrue(p_data["schedule"][0]["fallback_applied"])
        self.assertEqual(p_data["schedule"][0]["duration_days"], 7)
        self.assertEqual(p_data["schedule"][0]["timings"], ["08:00", "20:00"])
        self.assertIn("Default reminder time", p_data["html"])
        self.assertFalse(MedicineSchedule.objects.exists())
        sync.assert_not_called()

        # A legacy setting cannot authorize a new schedule.
        complete = self.upload([SAMPLE])
        c_data = complete.json()
        self.assertEqual(c_data["status"], "pending")
        self.assertFalse(c_data["auto_confirmed"])
        self.assertFalse(c_data["manual_required"])
        self.assertFalse(MedicineSchedule.objects.exists())
        tokens.assert_not_called()
        sync.assert_not_called()
        self.assertNotContains(self.client.get(reverse("settings")), "auto_confirm_prescriptions")
        self.confirm()
        self.assertEqual(MedicineSchedule.objects.filter(user=self.user, is_active=True).count(), 2)
        self.assertEqual(sync.call_count, 2)

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_partial_calendar_sync_failure_and_retry_without_duplicates(self, service, tokens):
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.side_effect = [
            {"id": "evt-1"},
            TimeoutError("transient"),
            {"id": "evt-2"},
        ]
        self.upload([SAMPLE])
        self.confirm()

        meds = list(MedicineSchedule.objects.filter(user=self.user).order_by("id"))
        self.assertEqual(len(meds), 2)
        self.assertTrue(meds[0].synced_to_calendar)
        self.assertFalse(meds[1].synced_to_calendar)

        history = self.client.session["bot_chat_history"]
        rx_card = next(m for m in reversed(history) if m.get("msg_type") == "extracted_schedule")
        self.assertTrue(rx_card["payload_json"]["can_retry"])

        retry_resp = self.client.post(
            reverse("retry_prescription_sync"),
            {"message_id": rx_card["id"]},
            follow=True,
        )
        self.assertContains(retry_resp, "now synced to Google Calendar")
        meds[1].refresh_from_db()
        self.assertTrue(meds[1].synced_to_calendar)
        self.assertEqual(meds[1].google_event_id, "evt-2")
        # 2 initial attempts (1 ok, 1 fail) + 1 retry for only the unsynced item = 3 total.
        self.assertEqual(insert.call_count, 3)

    def test_ocr_form_and_meal_timing_normalization(self):
        entry = {
            **SAMPLE,
            "dosage": "500 mg",
            "form": "Tablet",
            "meal_timing": "PC",
        }
        items = _normalize_prescription_entries([entry])
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["dosage"], "500 mg Tablet")
        self.assertEqual(items[0]["instructions"], "After Meal")

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_automated_flow_multiple_medicines_in_same_slot(self, service, tokens):
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.side_effect = [
            {"id": "evt-a1"}, {"id": "evt-a2"}, {"id": "evt-b1"}, {"id": "evt-b2"},
        ]
        today_iso = timezone.localdate().isoformat()
        entries = [
            {
                "name": "Amoxicillin",
                "dosage": "500 mg",
                "form": "Capsule",
                "frequency": "BD",
                "meal_timing": "After Meal",
                "duration_days": 5,
                "start_date": today_iso,
                "timing_slots": ["08:00", "21:00"],
                "unclear": False,
            },
            {
                "name": "Paracetamol",
                "dosage": "650 mg",
                "form": "Tablet",
                "frequency": "BD",
                "meal_timing": "After Meal",
                "duration_days": 5,
                "start_date": today_iso,
                "timing_slots": ["08:00", "21:00"],
                "unclear": False,
            },
        ]
        preview = self.upload(entries)
        data = preview.json()
        self.assertEqual(data["status"], "pending")
        self.assertEqual(len(data["schedule"]), 4)
        self.assertIn("Amoxicillin", data["html"])
        self.assertIn("Paracetamol", data["html"])
        self.assertFalse(MedicineSchedule.objects.exists())

        confirm_resp = self.confirm()
        self.assertEqual(confirm_resp.status_code, 200)
        self.assertEqual(MedicineSchedule.objects.filter(user=self.user, time_label="08:00 AM").count(), 2)
        self.assertEqual(MedicineSchedule.objects.filter(user=self.user, time_label="09:00 PM").count(), 2)
        self.assertEqual(insert.call_count, 4)

        dash = self.client.get(reverse("dashboard"))
        self.assertContains(dash, "Amoxicillin")
        self.assertContains(dash, "Paracetamol")

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_strict_json_shorthand_timings_frequency_per_day_and_timezone_sync(self, service, tokens):
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.return_value = {"id": "evt-tz"}
        today_iso = timezone.localdate().isoformat()
        entries = [
            {
                "name": "Med OD",
                "dosage": "10 mg Tablet",
                "frequency": "OD",
                "frequency_per_day": 1,
                "timings": ["08:00"],
                "duration_days": 4,
                "start_date": today_iso,
                "timezone": "Asia/Kolkata",
                "unclear": False,
            },
            {
                "name": "Med 1-0-1",
                "dosage": "500 mg Tablet",
                "frequency": "1-0-1",
                "frequency_per_day": 2,
                "timings": ["08:00", "20:00"],
                "duration_days": 3,
                "start_date": today_iso,
                "timezone": "America/New_York",
                "unclear": False,
            },
            {
                "name": "Med 1-1-1",
                "dosage": "250 mg Capsule",
                "frequency": "1-1-1",
                "frequency_per_day": 3,
                "timings": ["08:00", "14:00", "20:00"],
                "duration_days": 2,
                "start_date": today_iso,
                "timezone": "Europe/London",
                "unclear": False,
            },
        ]
        # Mismatched frequency_per_day or invalid timezone must be rejected cleanly.
        self.assertEqual(_normalize_prescription_entries([{**entries[0], "frequency_per_day": 2}]), [])
        self.assertEqual(_normalize_prescription_entries([{**entries[0], "timezone": "Mars/Olympus"}]), [])

        resp = self.upload(entries)
        data = resp.json()
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["schedule"][0]["frequency_per_day"], 1)
        self.assertEqual(data["schedule"][0]["timing"], "08:00")
        self.assertEqual(data["schedule"][0]["timings"], ["08:00"])
        self.assertEqual(data["schedule"][1]["frequency_per_day"], 2)
        self.assertEqual(data["schedule"][1]["timings"], ["08:00", "20:00"])
        self.assertEqual(data["schedule"][3]["frequency_per_day"], 3)
        self.assertEqual(data["schedule"][3]["timings"], ["08:00", "14:00", "20:00"])
        self.confirm()

        self.assertEqual(insert.call_count, 6)
        bodies = [call.kwargs["body"] for call in insert.call_args_list]
        self.assertEqual([b["start"]["timeZone"] for b in bodies], [
            "Asia/Kolkata",
            "America/New_York", "America/New_York",
            "Europe/London", "Europe/London", "Europe/London",
        ])
        self.assertEqual([b["end"]["timeZone"] for b in bodies], [
            "Asia/Kolkata",
            "America/New_York", "America/New_York",
            "Europe/London", "Europe/London", "Europe/London",
        ])
        from datetime import datetime
        from zoneinfo import ZoneInfo
        for body, clock in zip(bodies, ["08:00", "08:00", "20:00", "08:00", "14:00", "20:00"]):
            zone = ZoneInfo(body["start"]["timeZone"])
            start = datetime.fromisoformat(f"{today_iso}T{clock}").replace(tzinfo=zone)
            self.assertEqual(body["start"]["dateTime"], start.isoformat())
            self.assertEqual(body["end"]["dateTime"], (start + timedelta(minutes=15)).isoformat())
        self.assertEqual(bodies[0]["recurrence"], ["RRULE:FREQ=DAILY;COUNT=4"])
        self.assertEqual(bodies[1]["recurrence"], ["RRULE:FREQ=DAILY;COUNT=3"])
        self.assertEqual(bodies[3]["recurrence"], ["RRULE:FREQ=DAILY;COUNT=2"])

        # Shorthand aliases with slashes also normalize properly.
        self.assertEqual(_normalize_prescription_entries([
            {**entries[1], "frequency": "BD/1-0-1"},
        ])[0]["timings"], ["08:00", "20:00"])
        self.assertEqual(_normalize_prescription_entries([
            {**entries[2], "frequency": "TID/1-1-1"},
        ])[0]["timings"], ["08:00", "14:00", "20:00"])

    def test_normalize_schedule_item_missing_and_conflicting_defaults(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from .services.gemini_api import normalize_schedule_item
        from .views import _save_prescription

        today_ist = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
        cases = [
            {"name": "BlankRx", "dosage": "500 mg"},
            {"name": "ConflictFpd", "dosage": "500 mg", "frequency": "OD", "frequency_per_day": 3},
            {"name": "ConflictTimings", "dosage": "500 mg", "frequency": "OD", "timings": ["08:00", "14:00", "20:00"]},
            {"name": "ExpiredDate", "dosage": "500 mg", "start_date": "2020-01-01", "duration_days": 0, "timezone": "Invalid/TZ"},
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                norm = normalize_schedule_item(raw)
                self.assertEqual(norm["frequency_per_day"], 2)
                self.assertEqual(norm["timings"], ["08:00", "20:00"])
                self.assertEqual(norm["duration_days"], 7)
                self.assertEqual(norm["start_date"], today_ist)
                self.assertEqual(norm["timezone"], "Asia/Kolkata")
                self.assertTrue(norm["fallback_applied"])

        raw = [{"name": "DirectSave", "dose": "500 mg", "instructions": ""}]
        with self.assertRaises(ValidationError):
            _save_prescription(self.user, raw)
        self.assertFalse(MedicineSchedule.objects.exists())
        saved = _save_prescription(self.user, normalize_prescription_schedule(raw))
        self.assertEqual([med.time_label for med in saved], ["08:00 AM", "08:00 PM"])
        self.assertEqual(saved[0].start_date.isoformat(), today_ist)
        self.assertEqual(saved[0].end_date, saved[0].start_date + timedelta(days=6))
        self.assertTrue(saved[0].uses_default_time)

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_conflict_uses_reviewed_kolkata_preset_until_confirmed(self, service, tokens):
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.return_value = {"id": "test-event"}
        start = timezone.localdate().isoformat()
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        for override in [
            {"frequency": None, "timing_slots": ["15:00"]},
            {"frequency": "TID", "timing_slots": ["09:00", "18:00"]},
            {"frequency": "OD", "frequency_per_day": 2},
            {"frequency": "BD", "timing_slots": ["08:00", "08:00"]},
            {"frequency": "BD", "timing_slots": ["08:00", "25:00"]},
            {"frequency": "BD", "timings": ["07:00", "19:00"]},
            {"frequency": "OD (morning/night)", "timing_slots": []},
        ]:
            with self.subTest(override=override):
                entry = dict(SAMPLE, start_date=tomorrow, duration_days=None, timezone="Europe/London", **override)
                payload = self.upload([entry]).json()
                self.assertFalse(payload["manual_required"])
                self.assertNotIn("Enter Medicine Details", payload["html"])
                self.assertIn("Suggested schedule", payload["html"])
                self.assertEqual(len(payload["schedule"]), 2)
                for row in payload["schedule"]:
                    self.assertEqual(row["timings"], ["08:00", "20:00"])
                    self.assertEqual(row["frequency_per_day"], 2)
                    self.assertEqual(row["timezone"], "Asia/Kolkata")
                    self.assertEqual(row["duration_days"], 7)
                    self.assertEqual(row["start_date"], start)
        service.assert_not_called()
        self.assertFalse(MedicineSchedule.objects.exists())
        self.confirm()
        self.assertEqual(insert.call_count, 2)
        for hour, call in zip(("08", "20"), insert.call_args_list):
            event = call.kwargs["body"]
            self.assertEqual(event["start"]["dateTime"], f"{start}T{hour}:00:00+05:30")
            self.assertEqual(event["end"]["dateTime"], f"{start}T{hour}:15:00+05:30")
            self.assertEqual(event["start"]["timeZone"], "Asia/Kolkata")
            self.assertEqual(event["recurrence"], ["RRULE:FREQ=DAILY;COUNT=7"])
            self.assertEqual(event["reminders"], {
                "useDefault": False, "overrides": [{"method": "popup", "minutes": 0}],
            })

    def test_schedule_defaults_do_not_clear_ambiguous_identity_or_conditional_dosing(self):
        for changes in ({"unclear": True}, {"frequency": "PRN"}, {"unclear_note": "unclear dosage"}):
            payload = self.upload([dict(SAMPLE, **changes)]).json()
            self.assertTrue(payload["manual_required"])
            self.assertEqual(payload["schedule"], [])
            self.assertFalse(MedicineSchedule.objects.exists())

    def test_timing_fallback_and_canonical_explicit_schedule(self):
        today = timezone.localdate()
        future = (today + timedelta(days=5)).isoformat()
        for override in [
            {"timing_slots": ["?"]},
            {"timing_slots": ["9 AM", "09:00"]}, {"timing_slots": [False]},
            {"unclear": True, "unclear_note": "Timing unclear"},
        ]:
            with self.subTest(override=override):
                rows = normalize_prescription_schedule([dict(SAMPLE, start_date=future, **override)])
                self.assertEqual([r["timing"] for r in rows], ["08:00", "20:00"])
                for row in rows:
                    self.assertTrue(row["fallback_applied"])
                    self.assertEqual(row["frequency_per_day"], 2)
                    self.assertEqual(row["start_date"], today.isoformat())
                    self.assertEqual(row["duration_days"], 3)
        for missing in (None, [], [""]):
            rows = normalize_prescription_schedule([dict(SAMPLE, start_date=future, timing_slots=missing)])
            self.assertEqual(rows[0]["timings"], ["08:00", "20:00"])
            self.assertEqual(rows[0]["start_date"], future)
        explicit = dict(SAMPLE, frequency_per_day="2", start_date=future, duration_days="2 weeks")
        rows = normalize_prescription_schedule([explicit])
        self.assertEqual(rows[0]["timings"], ["09:00", "21:00"])
        self.assertEqual(rows[0]["start_date"], future)
        self.assertEqual(rows[0]["duration_days"], 14)
        self.assertFalse(rows[0]["fallback_applied"])

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.views.sync_medicine_event", return_value=True)
    def test_prn_is_excluded_without_losing_scheduled_medicine(self, sync, tokens):
        response = self.upload([SAMPLE, dict(SAMPLE, name="Conditional", frequency="PRN", unclear=True)])
        self.assertEqual(response.json()["excluded_prn"], ["Conditional"])
        self.assertIn("No recurring reminders for Conditional", response.json()["html"])
        self.assertEqual([row["name"] for row in response.json()["schedule"]], ["Sample A"] * 2)
        self.confirm()
        self.assertEqual(sync.call_count, 2)
        self.assertFalse(MedicineSchedule.objects.filter(name="Conditional").exists())

    @patch("healthmeate.views.sync_medicine_event")
    def test_invalid_expanded_rows_cannot_skip_validation(self, sync):
        from .views import _activate_prescription
        from django.test import RequestFactory
        request = RequestFactory().post("/")
        request.user = self.user
        for changes in [
            {"frequency_per_day": True}, {"timings": ["09:00", "09:00"]},
            {"timing": "21:01"}, {"time_label": "08:15 AM"}, {"duration_days": 0},
            {"duration_days": "3"}, {"start_date": "2027-02-30"},
            {"timezone": "../invalid"}, {"instructions": "Only as needed"},
            {"frequency": "TID"}, {"unclear": True}, {"dose": "other"},
        ]:
            with self.subTest(changes=changes):
                rows = normalize_prescription_schedule([SAMPLE])
                rows[-1].update(changes)
                with self.assertRaises(ValidationError):
                    _activate_prescription(request, [], {}, rows)
                self.assertFalse(MedicineSchedule.objects.exists())
                sync.assert_not_called()
        with self.assertRaises(ValidationError):
            _activate_prescription(request, [], {}, normalize_prescription_schedule([SAMPLE])[:1])

    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_calendar_reconnect_rejects_invalid_stored_course(self, service):
        from .services.google_calendar import sync_medicine_event
        today = timezone.localdate()
        base = dict(user=self.user, name="Sample", source="prescription", time_label="08:00 AM",
                    start_date=today, end_date=today + timedelta(days=2))
        for changes in ({"time_label": "invalid"}, {"end_date": None}, {"start_date": None},
                        {"end_date": today - timedelta(days=1)}):
            med = MedicineSchedule(**{**base, **changes})
            self.assertFalse(sync_medicine_event(self.user, med))
        self.assertFalse(sync_medicine_event(self.user, MedicineSchedule(**base), duration_days=7))
        service.assert_not_called()

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_manual_review_requires_latest_preview_and_explicit_confirmation(self, service, tokens):
        data = self.upload([dict(SAMPLE, frequency="TID", timing_slots=[])]).json()
        self.assertEqual([r["timing"] for r in data["schedule"]], ["08:00", "13:00", "20:00"])
        old = self.confirmation_fields()
        self.assertFalse(data["manual_required"])
        self.assertNotIn("manual", self.client.session["bot_chat_history"][-1])
        page = self.client.post(reverse("prescription_entry_mode"), {**old, "mode": "manual"}, follow=True)
        self.assertContains(page, "Enter Medicine Details", count=1)
        self.assertContains(page, 'value="13:00"')
        self.assertNotContains(page, ">Confirm</button>")
        message = self.client.session["bot_chat_history"][-1]
        start = (timezone.localdate() + timedelta(days=1)).isoformat()
        resp = self.client.post(reverse("confirm_manual_prescription"), {
            "message_id": message["id"], "manual_token": message["manual"]["token"],
            "name": "Reviewed medicine", "dosage": "500 mg capsule",
            "frequency": "Morning, Noon, Night", "instructions": "",
            "start_date": start, "duration_days": "7", "time_0": ["08:00", "13:00", "20:00"],
        })
        self.assertEqual(resp.status_code, 200)
        page = self.client.get(reverse("ai_bot"))
        for label in ("Reviewed medicine", "500 mg capsule", "Start " + start, "Do you approve",
                      "08:00 (Asia/Kolkata)", "13:00 (Asia/Kolkata)", "20:00 (Asia/Kolkata)"):
            self.assertContains(page, label)
        self.client.post(reverse("sync_prescription_calendar"), old)
        self.assertFalse(MedicineSchedule.objects.exists())
        tokens.assert_not_called()
        service.assert_not_called()
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.return_value = {"id": "test-event"}
        self.confirm()
        self.assertEqual(insert.call_count, 3)
        for hour, call in zip(("08", "13", "20"), insert.call_args_list):
            body = call.kwargs["body"]
            self.assertEqual(body["start"]["dateTime"], f"{start}T{hour}:00:00+05:30")
            self.assertEqual(body["recurrence"], ["RRULE:FREQ=DAILY;COUNT=7"])
            self.assertEqual(body["reminders"]["overrides"], [{"method": "popup", "minutes": 0}])

    @patch("healthmeate.services.google_calendar.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_reconnect_does_not_publish_unsynced_prescriptions(self, service, tokens):
        from .services.google_calendar import sync_user_pending_calendar_items
        self.upload([SAMPLE])
        self.confirm()
        self.assertEqual(sync_user_pending_calendar_items(self.user), (0, 0))
        service.assert_not_called()

    def test_manual_form_only_on_failure_or_request_and_disappears_after_success(self):
        failed = self.upload([]).json()
        self.assertTrue(failed["manual_required"])
        self.assertIn("Enter Medicine Details", failed["html"])
        for sample in (SAMPLE, dict(SAMPLE, timing_slots=[], duration_days=None)):
            result = self.upload([sample]).json()
            self.assertFalse(result["manual_required"])
            self.assertIn("Enter manually", result["html"])
            self.assertNotIn("Enter Medicine Details", result["html"])
            self.assertNotContains(self.client.get(reverse("ai_bot")), "Enter Medicine Details")
            fields = self.confirmation_fields()
            self.client.post(reverse("prescription_entry_mode"), {**fields, "mode": "manual"})
            self.client.post(reverse("sync_prescription_calendar"), fields)
            self.assertFalse(MedicineSchedule.objects.exists())
            message = self.client.session["bot_chat_history"][-1]
            self.assertTrue(message["manual"]["requested"])
            back = self.client.post(reverse("prescription_entry_mode"), {
                **fields, "preview_id": message["payload_json"]["preview_id"], "mode": "review",
            }, follow=True)
            self.assertContains(back, ">Confirm</button>")
            self.assertNotContains(back, "Enter Medicine Details")
            self.assertNotEqual(self.confirmation_fields(), fields)
            self.assertFalse(MedicineSchedule.objects.exists())

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.views.sync_medicine_event")
    @patch("healthmeate.services.gemini_api.requests.post")
    def test_gemini_503_cloud_vision_recovers_review_without_saving(self, post, sync):
        from unittest.mock import Mock
        from .services.google_vision import ENDPOINT
        failed = requests.Response()
        failed.status_code = 503
        fallback = Mock()
        start = (timezone.localdate() + timedelta(days=1)).isoformat()
        ocr_text = (
            f"Prescription\nStart date: {start}\n"
            "1. Example Alpha 500mg\nDispense: #21 capsules\n"
            "Sig: Take 1 capsule by mouth three (3) times\ndaily for seven (7) days.\n"
            "2. Example Beta 650mg\nSig: Take 1 tablet every six hours\n"
            "as needed for fever or pain. Do not exceed\n4 tablets in 24 hours."
        )
        fallback.json.return_value = {"responses": [{"fullTextAnnotation": {"text": ocr_text}}]}
        post.side_effect = [failed, fallback]
        response = self.post_image()
        data = response.json()
        self.assertEqual(post.call_count, 2)
        first, retry = post.call_args_list
        self.assertIn("generativelanguage.googleapis.com", first.args[0])
        self.assertEqual(retry.args[0], ENDPOINT)
        self.assertEqual(retry.kwargs["headers"]["x-goog-api-key"], "test-vision-secret")
        self.assertFalse(retry.kwargs["allow_redirects"])
        page = retry.kwargs["json"]["requests"][0]
        self.assertEqual(page["features"], [{"type": "DOCUMENT_TEXT_DETECTION"}])
        self.assertEqual(page["image"]["content"], first.kwargs["json"]["contents"][0]["parts"][1]["inlineData"]["data"])
        self.assertNotContains(response, "test-vision-secret")
        self.assertEqual(data["status"], "pending")
        self.assertFalse(data["manual_required"])
        self.assertIn(">Confirm</button>", data["html"])
        self.assertEqual(data["excluded_prn"], ["Example Beta"])
        self.assertEqual([r["timing"] for r in data["schedule"]], ["08:00", "13:00", "20:00"])
        for row in data["schedule"]:
            self.assertEqual(row["name"], "Example Alpha")
            self.assertEqual(row["dosage"], "500mg")
            self.assertEqual(row["duration_days"], 7)
            self.assertEqual(row["start_date"], start)
        self.assertFalse(MedicineSchedule.objects.exists())
        sync.assert_not_called()

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.services.google_vision.requests.post")
    def test_empty_malformed_or_unreadable_transcription_uses_ocr(self, post):
        post.return_value.json.return_value = {"responses": [{"textAnnotations": [{
            "description": "Example A 10 mg BD 9:15 AM and 19:45 for 5 days",
        }]}]}
        for primary in ([], "{invalid", [{"name": "Example"}],
                        [dict(SAMPLE, unclear=True, unclear_note="illegible OCR")]):
            with self.subTest(primary=primary):
                post.reset_mock()
                data = self.upload(primary).json()
                post.assert_called_once()
                self.assertEqual(data["status"], "pending")
                self.assertEqual(data["schedule"][0]["timings"], ["09:15", "19:45"])
                self.assertEqual(data["schedule"][0]["duration_days"], 5)

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.services.google_vision.extract_text")
    def test_success_and_prn_only_do_not_retry_vision(self, ocr):
        self.assertEqual(self.upload([SAMPLE]).json()["status"], "pending")
        self.assertEqual(self.upload([dict(SAMPLE, frequency="PRN")]).json()["schedule"], [])
        ocr.assert_not_called()

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.services.google_vision.requests.post")
    def test_vision_failure_uses_manual_form_without_disclosing_errors(self, post):
        for result in ({"responses": [{"error": {"message": "private detail"}}]},
                       {"responses": [{}]}, {"responses": []}, {"responses": [None]},
                       {"responses": [{"fullTextAnnotation": {"text": "unreadable"}}]},
                       requests.Timeout("private detail")):
            with self.subTest(result=result):
                post.side_effect = result if isinstance(result, Exception) else None
                post.return_value.json.return_value = result
                response = self.upload([])
                self.assertTrue(response.json()["manual_required"])
                self.assertContains(response, "Enter Medicine Details")
                self.assertNotContains(response, "private detail")
                self.assertNotContains(response, "test-vision-secret")
                self.assertNotIn("pending_prescription_reminders", self.client.session)
                self.assertFalse(MedicineSchedule.objects.exists())

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.services.google_vision.requests.post")
    def test_cloud_vision_checks_all_pages(self, post):
        from .services.google_vision import extract_text, OCRUnavailable
        pages = [{"fullTextAnnotation": {"text": text}} for text in ("page one", "page two")]
        post.return_value.json.return_value = {"responses": pages}
        self.assertEqual(extract_text(["one", "two"]), "page one\npage two")
        self.assertEqual(len(post.call_args.kwargs["json"]["requests"]), 2)
        post.return_value.json.return_value = {"responses": pages[:1]}
        with self.assertRaises(OCRUnavailable):
            extract_text(["one", "two"])

    def test_local_ocr_wrapped_dose_and_conflicting_directions(self):
        from .services.google_vision import parse_text
        result = parse_text("Medicine: Example Alpha\nDosage: 25 mg\nFrequency: OD x5 days")
        self.assertEqual(result[0]["name"], "Example Alpha")
        self.assertEqual(result[0]["duration_days"], 5)
        for conflict in ("BD or TID", "three (2) times daily", "OD for 3 days then BD for 5 days"):
            self.assertEqual(parse_text(f"Example Alpha 25 mg {conflict}"), [])

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.services.google_vision.requests.post")
    def test_gemini_timeout_retries_vision_only_once(self, post):
        post.side_effect = [requests.Timeout("gemini private"), requests.Timeout("vision private")]
        with self.assertLogs("healthmeate.services", level="WARNING") as captured:
            data = self.post_image().json()
        self.assertEqual(post.call_count, 2)
        self.assertTrue(data["manual_required"])
        self.assertNotIn("private", str(captured.output))
        self.assertNotIn("test-vision-secret", str(captured.output))
        self.assertFalse(MedicineSchedule.objects.exists())

    def test_reset_removes_session_uploads_but_preserves_other_sessions_and_reminders(self):
        from django.contrib.sessions.models import Session
        from django.test import Client

        self.upload([SAMPLE])
        self.confirm()
        self.upload([])
        self.upload([dict(SAMPLE, name="New")])
        directory = Path(settings.MEDIA_ROOT) / "prescriptions" / f"user_{self.user.pk}"
        files = set(directory.iterdir())
        self.assertEqual(len(files), 3)
        other = Client()
        other.force_login(self.user)
        with patch("healthmeate.views.extract_prescription_items", return_value=([], [])):
            other.post(reverse("parse_prescription"), {
                "prescription_file": SimpleUploadedFile("test.png", b"other session"),
            })
        unrelated, = set(directory.iterdir()) - files
        session_key = self.client.session.session_key
        self.client.post(reverse("reset_chat"))
        stored = Session.objects.get(session_key=session_key).get_decoded()
        for key in ("bot_started", "bot_state", "bot_chat_history", "pending_prescription_reminders"):
            self.assertNotIn(key, stored)
        self.assertEqual(list(directory.iterdir()), [unrelated])
        self.assertEqual(MedicineSchedule.objects.count(), 2)
        self.assertIn("bot_chat_history", other.session)

    def test_reset_only_deletes_owned_uploads_including_legacy_pdf(self):
        from .views import _prescription_storage
        storage = _prescription_storage(self.user.pk)
        directory = Path(storage.location)
        directory.mkdir(parents=True)
        legacy = directory / "résumé_3.pdf"
        legacy.write_bytes(b"old upload")
        other = _prescription_storage(self.user.pk + 1)
        target = Path(other.location) / "keep.jpg"
        target.parent.mkdir()
        target.write_bytes(b"other user")
        link = directory / "linked"
        link.symlink_to(target.parent, target_is_directory=True)
        session = self.client.session
        session["bot_chat_history"] = [
            {"msg_type": "prescription_upload", "file_url": url} for url in (
                storage.url(legacy.name), storage.url("missing.png"), other.url(target.name),
                storage.base_url + "../" + target.parent.name + "/keep.jpg",
                storage.base_url + "linked%2Fkeep.jpg", storage.url("linked/keep.jpg"),
            )
        ]
        session.save()
        self.client.post(reverse("ai_bot"), {"prompt": "reset chat"})
        self.assertFalse(legacy.exists())
        self.assertEqual(target.read_bytes(), b"other user")
        self.assertEqual(len(self.client.session["bot_chat_history"]), 1)

    def test_reset_retries_failed_file_removal(self):
        self.upload([])
        files = list(Path(settings.MEDIA_ROOT).rglob("*.png"))
        self.assertEqual(len(files), 1)
        with patch("pathlib.Path.unlink", side_effect=PermissionError), self.assertLogs("healthmeate.views"):
            self.client.post(reverse("reset_chat"))
        self.assertNotIn("bot_chat_history", self.client.session)
        self.assertTrue(files[0].exists())
        self.client.post(reverse("start_bot"))
        self.assertFalse(files[0].exists())

    @override_settings(GOOGLE_VISION_API_KEY="test-vision-secret")
    @patch("healthmeate.services.gemini_api.requests.post")
    def test_provider_auth_errors_log_only_safe_codes_and_show_manual_entry(self, post):
        errors = []
        for status, reason in ((401, "ACCESS_TOKEN_TYPE_UNSUPPORTED"), (403, "ACCESS_DENIED")):
            response = requests.Response()
            response.status_code = status
            response._content = json.dumps({"error": {
                "message": "private provider detail", "details": [{"reason": reason}],
            }}).encode()
            errors.append(response)
        post.side_effect = errors
        with self.assertLogs("healthmeate.services", level="WARNING") as captured:
            result = self.post_image().json()
        self.assertIn("Gemini vision request failed (HTTPError, status=401, reason=ACCESS_TOKEN_TYPE_UNSUPPORTED)",
                      captured.output[0])
        self.assertIn("Cloud Vision OCR failed (HTTPError, status=403, reason=ACCESS_DENIED)", captured.output[1])
        for secret in ("private provider detail", "test-vision-secret", "test-only"):
            self.assertNotIn(secret, str(captured.output) + str(result))
        self.assertTrue(result["manual_required"])
        self.assertNotIn("pending_prescription_reminders", self.client.session)
        self.assertFalse(MedicineSchedule.objects.exists())

    @override_settings(GEMINI_API_KEY="primary-keysecondary-key", GOOGLE_VISION_API_KEY="secondary-key")
    def test_concatenated_keys_raise_safe_configuration_warning(self):
        from .apps import check_prescription_keys
        warning, = check_prescription_keys(None)
        self.assertEqual(warning.id, "healthmeate.W001")
        self.assertNotIn("secondary-key", str(warning))

    @override_settings(GOOGLE_CLIENT_ID="client", GOOGLE_CLIENT_SECRET="secret",
                       GOOGLE_REDIRECT_URI="http://localhost:8000/auth/google/callback/")
    @patch("healthmeate.views.sync_user_pending_calendar_items", return_value=(0, 0))
    @patch("healthmeate.views.http_requests.post")
    def test_shared_calendar_redirect_and_scope_validation(self, exchange, sync):
        from urllib.parse import parse_qs, urlparse
        from .models import UserProfile
        from .services.google_calendar import GOOGLE_CALENDAR_SCOPE
        exchange.return_value.status_code = 200
        for scope, valid in (("openid email", False), (GOOGLE_CALENDAR_SCOPE + ".readonly", False),
                             ("https://www.googleapis.com/auth/calendar", True), (GOOGLE_CALENDAR_SCOPE, True)):
            sync.reset_mock()
            auth = self.client.get(reverse("google_calendar_connect"), {"next": "/bot/"})
            params = parse_qs(urlparse(auth.url).query)
            self.assertEqual(params["scope"], [GOOGLE_CALENDAR_SCOPE])
            self.assertEqual(params["access_type"], ["offline"])
            self.assertEqual(params["prompt"], ["consent"])
            exchange.return_value.json.return_value = {
                "access_token": "token", "refresh_token": "refresh", "scope": scope, "expires_in": 3600,
            }
            callback = urlparse(params["redirect_uri"][0]).path
            reply = self.client.get(callback, {"state": params["state"][0], "code": "test"})
            self.assertEqual(reply.url, "/bot/")
            self.assertEqual(exchange.call_args.kwargs["data"]["redirect_uri"], params["redirect_uri"][0])
            profile = UserProfile.objects.get(user=self.user)
            self.assertEqual(profile.google_calendar_connected, valid)
            self.assertEqual(sync.called, valid)
            self.assertNotIn("google_cal_state", self.client.session)
            if valid:
                self.assertEqual(profile.google_refresh_token, "refresh")
                self.assertGreater(profile.google_token_expiry, timezone.now())
            else:
                self.assertFalse(profile.google_access_token)

    @override_settings(GOOGLE_CLIENT_ID="client", GOOGLE_CLIENT_SECRET="secret")
    @patch("googleapiclient.discovery.build")
    @patch("google.oauth2.reauth.refresh_grant")
    def test_calendar_refresh_persists_new_credentials(self, refresh, build):
        from .models import UserProfile
        from .services.google_calendar import _get_calendar_service
        profile, _ = UserProfile.objects.update_or_create(user=self.user, defaults={
            "google_calendar_connected": True, "google_refresh_token": "old-refresh",
            "google_access_token": "old-access", "google_token_expiry": timezone.now() - timedelta(hours=1),
        })
        expiry = (timezone.now() + timedelta(hours=1)).replace(tzinfo=None)
        refresh.return_value = ("access", "renewed", expiry, {}, None)
        self.assertIs(_get_calendar_service(self.user), build.return_value)
        self.assertEqual(refresh.call_args.args[1:5],
                         ("https://oauth2.googleapis.com/token", "old-refresh", "client", "secret"))
        profile.refresh_from_db()
        self.assertEqual(profile.google_refresh_token, "renewed")
        self.assertEqual(profile.google_access_token, "access")
        self.assertGreater(profile.google_token_expiry, timezone.now())

    @patch("healthmeate.views.has_google_calendar_tokens", return_value=True)
    @patch("healthmeate.services.google_calendar._get_calendar_service")
    def test_disabled_calendar_preserves_reminders_and_allows_retry(self, service, tokens):
        from googleapiclient.errors import HttpError
        from httplib2 import Response
        from .services.google_calendar import API_DISABLED
        insert = service.return_value.events.return_value.insert
        insert.return_value.execute.side_effect = HttpError(Response({"status": "403"}), json.dumps({
            "error": {"message": "private message", "details": [{"reason": "SERVICE_DISABLED"}]},
        }).encode())
        self.upload([SAMPLE])
        with self.assertLogs("healthmeate.services.google_calendar") as captured:
            response = self.confirm()
        self.assertContains(response, API_DISABLED)
        self.assertNotIn("private message", str(captured.output))
        self.assertEqual(insert.call_count, 1)
        self.assertEqual(MedicineSchedule.objects.filter(synced_to_calendar=False).count(), 2)
        card = next(m for m in self.client.session["bot_chat_history"] if m["msg_type"] == "extracted_schedule")
        insert.return_value.execute.side_effect = [{"id": "event1"}, {"id": "event2"}]
        self.client.post(reverse("retry_prescription_sync"), {"message_id": card["id"]})
        self.assertEqual(MedicineSchedule.objects.filter(synced_to_calendar=True).count(), 2)
        updated = next(m for m in self.client.session["bot_chat_history"] if m["id"] == card["id"])
        self.assertFalse(updated["payload_json"]["calendar_issue"])
