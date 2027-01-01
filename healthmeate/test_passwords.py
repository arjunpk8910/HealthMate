import os
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core.management import call_command, CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

User = get_user_model()


class PasswordPolicyTests(TestCase):
    def test_registration_rejects_each_missing_requirement_before_creation(self):
        cases = [
            ("Cedar7!", "at least 8 characters"),
            ("cedar72!", "uppercase"),
            ("CEDAR72!", "lowercase"),
            ("CedarOak!", "number"),
            ("Cedar728", "special character"),
            ("Cedar72 ", "special character"),
            ("Cedar72\t", "special character"),
            ("Cedar72\u200b", "special character"),
            ("Marigold1!", "too similar"),
        ]
        for password, message in cases:
            with self.subTest(password=password):
                response = self.client.post(reverse("register"), {
                    "full_name": "Marigold",
                    "email": "member@example.com",
                    "password": password,
                })
                self.assertContains(response, "auth-alert error")
                self.assertContains(response, message)
                self.assertFalse(User.objects.exists())

    def test_rejected_reset_preserves_password_and_reset_link(self):
        user = User.objects.create_user(username="member", password="Old!Key8")
        original_hash = user.password
        token = default_token_generator.make_token(user)
        path = reverse("reset_password", args=[urlsafe_base64_encode(force_bytes(user.pk)), token])
        response = self.client.post(path, {"password": "Cedar728", "confirm_password": "Cedar728"})
        self.assertContains(response, "Your password must include")
        user.refresh_from_db()
        self.assertEqual(user.password, original_hash)
        self.assertTrue(default_token_generator.check_token(user, token))

    def test_profile_and_settings_reject_weak_changes_and_keep_session_on_success(self):
        user = User.objects.create_user(username="member", password="legacy")
        self.client.force_login(user)
        current = "legacy"
        for page, new in [("profile", "Cedar72!"), ("settings", "Éclair7_")]:
            with self.subTest(page=page):
                original_hash = user.password
                response = self.change_password(page, current, "cedar72!")
                self.assertContains(response, "Your password must include")
                user.refresh_from_db()
                self.assertEqual(user.password, original_hash)

                response = self.change_password(page, current, new)
                self.assertTrue(response.wsgi_request.user.is_authenticated)
                user.refresh_from_db()
                self.assertTrue(user.check_password(new))
                current = new

    def test_password_change_requires_current_password_and_matching_confirmation(self):
        user = User.objects.create_user(username="member", password="Old!Key8")
        self.client.force_login(user)
        original_hash = user.password
        response = self.change_password("profile", "wrong", "Cedar72!")
        self.assertContains(response, "Current password is incorrect")
        response = self.change_password("settings", "Old!Key8", "Cedar72!", "Different7!")
        self.assertContains(response, "New passwords do not match")
        user.refresh_from_db()
        self.assertEqual(user.password, original_hash)

    def test_first_local_password_also_requires_validation(self):
        user = User.objects.create_user(username="google-only", password=None)
        self.client.force_login(user)
        self.change_password("settings", "", "Cedar728")
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        self.change_password("settings", "", "Cedar72!")
        user.refresh_from_db()
        self.assertTrue(user.check_password("Cedar72!"))

    def change_password(self, page, current, new, confirm=None):
        return self.client.post(reverse(page), {
            "action": "change_password",
            "current_password": current,
            "new_password": new,
            "confirm_password": new if confirm is None else confirm,
        }, follow=True)

    def test_ensure_admin_requires_valid_password_before_creating_or_updating(self):
        for password in ("", "Cedar728"):
            with patch.dict(os.environ, DJANGO_SUPERUSER_PASSWORD=password):
                with self.assertRaises(CommandError):
                    call_command("ensure_admin")
                self.assertFalse(User.objects.exists())

        output = StringIO()
        with patch.dict(os.environ, DJANGO_SUPERUSER_PASSWORD="Cedar72!"):
            call_command("ensure_admin", stdout=output)
        self.assertNotIn("Cedar72!", output.getvalue())
        admin = User.objects.get(username="admin")
        self.assertTrue(admin.check_password("Cedar72!"))
        original_hash = admin.password
        with patch.dict(os.environ, DJANGO_SUPERUSER_PASSWORD="Cedar728"):
            with self.assertRaises(CommandError):
                call_command("ensure_admin")
        admin.refresh_from_db()
        self.assertEqual(admin.password, original_hash)
