from django.apps import AppConfig
from django.conf import settings
from django.core.checks import Warning, register


class HealthmeateConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "healthmeate"


@register()
def check_prescription_keys(app_configs, **kwargs):
    gemini = settings.GEMINI_API_KEY
    vision = settings.GOOGLE_VISION_API_KEY
    if gemini and vision and gemini != vision and (vision in gemini or gemini in vision):
        return [Warning(
            "The Gemini and Cloud Vision credentials appear concatenated.",
            hint="Set GEMINI_API_KEY and GOOGLE_VISION_API_KEY separately and restart Django.",
            id="healthmeate.W001",
        )]
    return []
