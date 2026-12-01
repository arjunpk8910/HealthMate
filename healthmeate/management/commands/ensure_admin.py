from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from healthmeate.services.health_data import provision_user_health_data


class Command(BaseCommand):
    help = "Create or update the local development admin user (admin / admin)."

    def handle(self, *args, **options):
        User = get_user_model()
        user, created = User.objects.get_or_create(
            username="admin",
            defaults={
                "email": "admin@healthmate.local",
                "first_name": "Admin",
                "is_staff": True,
                "is_superuser": True,
                "is_active": True,
            },
        )
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        if not user.email:
            user.email = "admin@healthmate.local"
        if not user.first_name:
            user.first_name = "Admin"
        user.set_password("admin")
        user.save()
        provision_user_health_data(user, full_name="HealthMate Admin")

        action = "Created" if created else "Updated"
        self.stdout.write(
            self.style.SUCCESS(
                f"{action} local dev superuser 'admin' (password: 'admin'). "
                "Note: change this password before any production deployment."
            )
        )
