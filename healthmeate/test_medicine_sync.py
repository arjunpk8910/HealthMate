from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from googleapiclient.errors import HttpError
from httplib2 import Response

from .models import MedicineSchedule, UserProfile


@override_settings(GOOGLE_CLIENT_ID="client", GOOGLE_CLIENT_SECRET="secret")
class ManualMedicineSyncTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="sync-test")
        self.client.force_login(self.user)
        self.profile = UserProfile.objects.create(
            user=self.user, google_calendar_connected=True, google_refresh_token="refresh",
        )
        self.url = reverse("manual_medicine_sync")
        self.today = timezone.localdate()
        service = patch("healthmeate.services.google_calendar._get_calendar_service")
        self.service = service.start()
        self.addCleanup(service.stop)
        self.events = self.service.return_value.events.return_value
        self.insert = self.events.insert

    def dose(self, **options):
        defaults = dict(user=self.user, name="Sample", dose="Example dose", time_label="08:00 AM",
                        start_date=self.today, end_date=self.today + timedelta(days=6))
        return MedicineSchedule.objects.create(**{**defaults, **options})

    def test_requires_session_post_csrf_and_calendar(self):
        self.assertEqual(Client().post(self.url).status_code, 401)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(self.url).status_code, 403)
        self.profile.google_calendar_connected = False
        self.profile.save()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.json()["success"])
        self.assertTrue(response.json()["errors"])
        self.service.assert_not_called()

    def test_no_pending(self):
        self.assertEqual(self.client.post(self.url).json(), {
            "success": True, "synced": 0, "skipped": 0, "failed": 0, "errors": [],
        })
        self.service.assert_not_called()

    def test_only_eligible_doses_and_repeat_is_safe(self):
        self.dose(user=get_user_model().objects.create_user(username="other"))
        self.dose(is_active=False)
        self.dose(taken=True, status="Taken")
        self.dose(status="Cancelled")
        self.dose(end_date=self.today - timedelta(days=2))
        self.dose(google_event_id="existing")
        self.dose(synced_to_calendar=True)
        upcoming = self.today + timedelta(days=2)
        med = self.dose(start_date=upcoming, source="prescription", time_zone="Asia/Kolkata")
        self.insert.return_value.execute.return_value = {"id": "event1"}
        result = self.client.post(self.url, {"timezone": "America/New_York"}).json()
        self.assertEqual(result, {"success": True, "synced": 1, "skipped": 2, "failed": 0, "errors": []})
        med.refresh_from_db()
        self.assertTrue(med.synced_to_calendar)
        self.assertEqual(med.google_event_id, "event1")
        self.assertEqual(med.status, "Synced")
        body = self.insert.call_args.kwargs["body"]
        self.assertEqual(body["summary"], "Sample (Example dose)")
        self.assertIn("08:00 AM", body["description"])
        self.assertIn("Example dose", body["description"])
        self.assertEqual(body["start"], {"dateTime": f"{upcoming}T08:00:00+05:30", "timeZone": "Asia/Kolkata"})
        self.assertEqual(body["end"]["dateTime"], f"{upcoming}T08:15:00+05:30")
        self.assertEqual(body["recurrence"], ["RRULE:FREQ=DAILY;COUNT=5"])
        self.assertEqual(body["reminders"], {"useDefault": False, "overrides": [{"method": "popup", "minutes": 0}]})
        self.assertEqual(self.client.post(self.url).json()["skipped"], 3)
        self.insert.assert_called_once()

    def test_partial_timeout_retry_recovers_existing_event(self):
        self.dose()
        lost = self.dose(time_label="20:00")
        self.dose(time_label="14:00")
        self.insert.return_value.execute.side_effect = [
            {"id": "first"}, TimeoutError("private detail"), {"id": "last"},
            HttpError(Response({"status": "409"}), b'{}'),
        ]
        result = self.client.post(self.url, {"timezone": "Europe/London"}).json()
        self.assertFalse(result["success"])
        self.assertEqual((result["synced"], result["failed"]), (2, 1))
        self.assertNotIn("private detail", str(result))
        body = self.insert.call_args_list[1].kwargs["body"]
        self.assertEqual(body["start"]["timeZone"], "Europe/London")
        self.events.get.return_value.execute.return_value = {"id": body["id"], "status": "confirmed"}
        retry = self.client.post(self.url, {"timezone": "Europe/London"}).json()
        self.assertTrue(retry["success"])
        self.assertEqual((retry["synced"], retry["skipped"]), (1, 2))
        self.assertEqual(self.insert.call_args.kwargs["body"]["id"], body["id"])
        lost.refresh_from_db()
        self.assertEqual(lost.google_event_id, body["id"])

    def test_revoked_token_stops_batch(self):
        self.dose()
        self.dose()
        self.insert.return_value.execute.side_effect = HttpError(Response({"status": "401"}), b'{}')
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["failed"], 2)
        self.insert.assert_called_once()

    def test_extended_property_and_update_or_recreate_on_deleted_event(self):
        med = self.dose()
        self.insert.return_value.execute.return_value = {"id": "evt-initial"}
        first = self.client.post(self.url).json()
        self.assertEqual((first["synced"], first["skipped"]), (1, 0))
        body = self.insert.call_args.kwargs["body"]
        self.assertEqual(
            body["extendedProperties"],
            {"private": {"healthmateReminderId": str(med.pk)}},
        )
        # Updating an existing synced medicine patches the stored event ID rather than duplicating it.
        self.events.patch.return_value.execute.return_value = {"id": "evt-initial"}
        self.client.post(reverse("add_medicine"), {
            "name": med.name,
            "dose": "Updated dose",
            "time_label": med.time_label,
            "duration_days": "7",
            "instructions": "After dinner",
        })
        self.events.patch.assert_called_once()
        self.assertEqual(self.events.patch.call_args.kwargs["eventId"], "evt-initial")
        self.insert.assert_called_once()

        # If the remote event was deleted (404), recreate it and persist the new event ID.
        self.events.patch.side_effect = HttpError(Response({"status": "404"}), b'{}')
        self.insert.return_value.execute.return_value = {"id": "evt-recreated"}
        med.refresh_from_db()
        from .services.google_calendar import sync_medicine_event
        self.assertTrue(sync_medicine_event(self.user, med))
        med.refresh_from_db()
        self.assertEqual(med.google_event_id, "evt-recreated")
        self.assertEqual(self.insert.call_count, 2)
