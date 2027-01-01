import os

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from healthmeate.services.health_data import provision_user_health_data


class Command(BaseCommand):
    help = "Create or update the local development admin using DJANGO_SUPERUSER_PASSWORD."

    def handle(self, *args, **options):
        password = os.getenv("DJANGO_SUPERUSER_PASSWORD")
        if not password:
            raise CommandError("Set DJANGO_SUPERUSER_PASSWORD before running ensure_admin.")

        User = get_user_model()
        user = User.objects.filter(username="admin").first()
        created = user is None
        if created:
            user = User(username="admin")
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        if not user.email:
            user.email = "admin@healthmate.local"
        if not user.first_name:
            user.first_name = "Admin"
        try:
            validate_password(password, user=user)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc

        user.set_password(password)
        user.save()
        provision_user_health_data(user, full_name="HealthMate Admin")

        action = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{action} local dev superuser 'admin'."))
