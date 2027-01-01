from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import Appointment, UserProfile


class GuestAccessTests(TestCase):
    def start(self, client):
        response = client.post(reverse("guest_login"), {"confirm": "yes"})
        self.assertRedirects(response, reverse("dashboard"))

    def test_confirmation_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        login = client.get(reverse("login"))
        self.assertContains(login, "Continue as Guest")
        self.assertContains(login, "permanently deleted")
        url = reverse("guest_login")
        self.assertEqual(client.get(url).status_code, 405)
        self.assertEqual(client.post(url, {"confirm": "yes"}).status_code, 403)
        client.defaults["HTTP_X_CSRFTOKEN"] = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(client.post(url).status_code, 400)
        self.assertNotIn("guest", client.session)
        self.start(client)
        self.assertFalse(get_user_model().objects.exists())
        self.assertFalse(UserProfile.objects.exists())

    def test_isolated_sessions_and_logout(self):
        previous = self.client.session
        previous["bot_chat_history"] = ["private"]
        previous.save()
        self.start(self.client)
        other = Client()
        self.start(other)
        session = self.client.session
        key = session.session_key
        self.assertNotEqual(key, previous.session_key)
        self.assertNotEqual(key, other.session.session_key)
        self.assertNotIn("bot_chat_history", session)
        self.assertNotIn("_auth_user_id", session)
        self.assertLessEqual(session.get_expiry_age(), 3600)
        self.client.get(reverse("logout_view"))
        self.assertFalse(Session.objects.filter(pk=key).exists())
        self.client.cookies[settings.SESSION_COOKIE_NAME] = key
        self.assertEqual(self.client.get("/").status_code, 302)
        self.assertContains(other.get("/"), "Guest preview")

    def test_read_only_preview_and_direct_access(self):
        member = get_user_model().objects.create_user(username="private-member")
        UserProfile.objects.create(user=member, full_name="Private Name")
        self.start(self.client)
        for page in ("dashboard", "dr_booking", "reports", "ai_bot", "workout_plans"):
            response = self.client.get(reverse(page))
            self.assertContains(response, "Guest preview")
            self.assertNotContains(response, "Private Name")
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(self.client.post(reverse(page)).status_code, 403)
        for url in ("/profile/", "/settings/", "/admin-panel/", "/booking/1/ics/", "/reports/1/pdf/"):
            self.assertRedirects(self.client.get(url), f"/login/?next={url}", fetch_redirect_response=False)
        for url in ("/vitals/update/", "/medicines/add/", "/booking/cancel/", "/bot/start/", "/bot/parse-prescription/"):
            self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(Appointment.objects.exists())
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_account_transition(self):
        self.start(self.client)
        guest_key = self.client.session.session_key
        member = get_user_model().objects.create_user(username="member")
        self.client.force_login(member)
        self.assertNotIn("guest", self.client.session)
        self.assertNotIn("_session_expiry", self.client.session)
        self.assertNotEqual(self.client.session.session_key, guest_key)
        self.client.post(reverse("guest_login"), {"confirm": "yes"})
        self.assertEqual(self.client.session["_auth_user_id"], str(member.pk))

    @override_settings(GOOGLE_CLIENT_ID="client", GOOGLE_CLIENT_SECRET="secret")
    def test_calendar_callback_requires_original_session(self):
        member = get_user_model().objects.create_user(username="owner")
        owner = Client()
        owner.force_login(member)
        consent = owner.get(reverse("google_calendar_connect"))
        state = parse_qs(urlparse(consent.url).query)["state"][0]
        self.start(self.client)
        callback = reverse("google_calendar_callback")
        response = self.client.get(callback, {"state": state})
        self.assertTrue(response.url.startswith(reverse("login")))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(self.client.session["guest"])

    def test_private_uploads(self):
        owner = get_user_model().objects.create_user(username="owner")
        other = get_user_model().objects.create_user(username="other")
        photo = "profile_photos/example.jpg"
        UserProfile.objects.create(user=owner, full_name="Owner", profile_photo=photo)
        self.start(self.client)
        with TemporaryDirectory() as root, self.settings(MEDIA_ROOT=root):
            for path in (photo, f"prescriptions/user_{owner.pk}/sample.pdf"):
                file = Path(root) / path
                file.parent.mkdir(parents=True)
                file.write_bytes(b"private")
                url = reverse("private_media", args=[path])
                self.assertEqual(self.client.get(url).status_code, 302)
                member = Client()
                member.force_login(other)
                self.assertEqual(member.get(url).status_code, 404)
                member.force_login(owner)
                response = member.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(b"".join(response.streaming_content), b"private")
