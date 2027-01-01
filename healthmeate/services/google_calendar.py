from datetime import datetime, time, timedelta, timezone as dt_timezone
import logging
import re

from django.conf import settings
from django.utils import timezone

from ..models import Appointment, MedicineSchedule, UserProfile

logger = logging.getLogger(__name__)

GOOGLE_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"


def _parse_time_label(time_label: str) -> time:
    """Parse common time strings like '08:00 AM', '2:30 PM', or '14:30'."""
    raw = (time_label or "").strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
    return time(8, 0)


def _build_medicine_rrule(med, start_date) -> list[str]:
    """Build an RFC 5545 RRULE so Google Calendar repeats daily alarms for COUNT days."""
    if med.end_date and med.end_date >= start_date:
        days = (med.end_date - start_date).days + 1
    else:
        match = re.search(r"(\d+)\s*day", (med.instructions or "").lower())
        days = int(match.group(1)) if match else 7
    days = max(1, min(90, days))
    return [f"RRULE:FREQ=DAILY;COUNT={days}"]


def has_google_calendar_tokens(user) -> bool:
    """Return True if the user has connected Google Calendar with OAuth tokens."""
    if not user or not user.is_authenticated:
        return False
    profile = UserProfile.objects.filter(user=user).first()
    if not profile or not profile.google_calendar_connected:
        return False
    return bool(profile.google_access_token or profile.google_refresh_token)


def disconnect_google_calendar(user) -> None:
    """Disable Google Calendar sync and clear stored OAuth tokens for the user."""
    if not user or not user.is_authenticated:
        return
    profile = UserProfile.objects.filter(user=user).first()
    if not profile:
        return
    profile.google_calendar_connected = False
    profile.google_access_token = ""
    profile.google_refresh_token = ""
    profile.google_token_expiry = None
    profile.save(
        update_fields=[
            "google_calendar_connected",
            "google_access_token",
            "google_refresh_token",
            "google_token_expiry",
        ]
    )


def _get_calendar_service(user):
    """Build an authenticated Google Calendar v3 client for this specific user, refreshing expired tokens."""
    if not user or not user.is_authenticated:
        return None

    profile = UserProfile.objects.filter(user=user).first()
    if not profile or not profile.google_calendar_connected:
        return None
    if not profile.google_access_token and not profile.google_refresh_token:
        return None

    client_id = getattr(settings, "GOOGLE_CLIENT_ID", "").strip()
    client_secret = getattr(settings, "GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return None

    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        expiry = None
        if profile.google_token_expiry:
            if timezone.is_aware(profile.google_token_expiry):
                expiry = profile.google_token_expiry.astimezone(dt_timezone.utc).replace(tzinfo=None)
            else:
                expiry = profile.google_token_expiry

        creds = Credentials(
            token=profile.google_access_token or None,
            refresh_token=profile.google_refresh_token or None,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=[GOOGLE_CALENDAR_SCOPE],
            expiry=expiry,
        )

        if (not creds.token or creds.expired) and creds.refresh_token:
            creds.refresh(GoogleAuthRequest())
            profile.google_access_token = creds.token or ""
            if creds.expiry:
                profile.google_token_expiry = (
                    timezone.make_aware(creds.expiry, dt_timezone.utc)
                    if timezone.is_naive(creds.expiry)
                    else creds.expiry
                )
            profile.save(update_fields=["google_access_token", "google_token_expiry"])

        return build("calendar", "v3", credentials=creds, cache_discovery=False)
    except Exception as exc:
        logger.warning("Unable to initialize Google Calendar client for user %s: %s", user.pk, exc)
        return None


def _upsert_calendar_event(service, existing_event_id: str, body: dict) -> str:
    """Patch existing event or insert a new one, recovering if an old event was deleted remotely."""
    if existing_event_id:
        try:
            service.events().patch(
                calendarId="primary",
                eventId=existing_event_id,
                body=body,
            ).execute()
            return existing_event_id
        except Exception as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status not in (404, 410):
                raise
    created = service.events().insert(calendarId="primary", body=body).execute()
    return created.get("id", "")


def sync_medicine_event(user, med) -> bool:
    """Create or update a recurring Google Calendar event with a 0-min native reminder in the user's primary calendar."""
    service = _get_calendar_service(user)
    if service is None:
        return False

    tz_name = getattr(settings, "TIME_ZONE", "Asia/Kolkata")
    target_date = med.start_date or timezone.localdate()
    parsed_time = _parse_time_label(med.time_label)
    start_dt = datetime.combine(target_date, parsed_time)
    end_dt = start_dt + timedelta(minutes=15)

    status_prefix = "✓ Taken" if med.taken else "💊 Medicine Alarm"
    if med.uses_default_time:
        status_prefix += " (default reminder time)"
    summary = f"{status_prefix}: {med.name} ({med.dose})"
    description = (
        f"HealthMate Medicine Reminder\n"
        f"Medicine: {med.name}\n"
        f"Dose: {med.dose}\n"
        f"Time: {med.time_label}\n"
        f"Status: {med.status}\n"
        f"Instructions: {med.instructions or 'As prescribed'}"
    )

    body = {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz_name},
        "end": {"dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz_name},
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": 0},
            ],
        },
        "recurrence": _build_medicine_rrule(med, target_date),
    }

    try:
        event_id = _upsert_calendar_event(service, med.google_event_id, body)
        if not event_id:
            return False
        med.google_event_id = event_id
        med.synced_to_calendar = True
        med.save(update_fields=["google_event_id", "synced_to_calendar"])
        return True
    except Exception as exc:
        logger.warning("Google Calendar medicine sync failed (%s)", type(exc).__name__)
        return False


def delete_medicine_event(user, med) -> bool:
    """Delete a MedicineSchedule's event from the user's primary Google Calendar."""
    if not getattr(med, "google_event_id", ""):
        return False
    service = _get_calendar_service(user)
    if service is None:
        return False
    try:
        service.events().delete(calendarId="primary", eventId=med.google_event_id).execute()
        return True
    except Exception as exc:
        logger.warning("Google Calendar medicine delete failed for user %s: %s", user.pk, exc)
        return False


def sync_appointment_event(user, appt) -> bool:
    """Create or update a Google Calendar event for a doctor Appointment in the user's primary calendar."""
    service = _get_calendar_service(user)
    if service is None:
        return False

    tz_name = getattr(settings, "TIME_ZONE", "Asia/Kolkata")
    start_dt = datetime.combine(appt.appointment_date, appt.appointment_time)
    end_dt = start_dt + timedelta(minutes=45)

    body = {
        "summary": f"HealthMate {appt.visit_type}: {appt.doctor.name}",
        "location": appt.doctor.hospital,
        "description": (
            f"Doctor: {appt.doctor.name} ({appt.doctor.specialty})\n"
            f"Hospital: {appt.doctor.hospital}\n"
            f"Fee: ₹{appt.fee_inr}\n"
            f"Meeting ID: {appt.meeting_id}\n"
            f"Reason: {appt.reason or 'General consultation'}"
        ),
        "start": {"dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz_name},
        "end": {"dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz_name},
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": 30}],
        },
    }

    try:
        appt.google_event_id = _upsert_calendar_event(service, appt.google_event_id, body)
        appt.save(update_fields=["google_event_id"])
        return True
    except Exception as exc:
        logger.warning("Google Calendar appointment sync failed for user %s: %s", user.pk, exc)
        return False


def delete_appointment_event(user, appt) -> bool:
    """Delete an Appointment's Google Calendar event when cancelled."""
    if not getattr(appt, "google_event_id", ""):
        return False
    service = _get_calendar_service(user)
    if service is None:
        return False
    try:
        service.events().delete(calendarId="primary", eventId=appt.google_event_id).execute()
        appt.google_event_id = ""
        appt.save(update_fields=["google_event_id"])
        return True
    except Exception as exc:
        logger.warning("Google Calendar appointment delete failed for user %s: %s", user.pk, exc)
        return False


def sync_user_pending_calendar_items(user) -> tuple[int, int]:
    """Sync all unsynced active medicines and scheduled appointments for the user."""
    if not has_google_calendar_tokens(user):
        return 0, 0

    synced_appts = 0
    for appt in Appointment.objects.filter(
        user=user,
        status=Appointment.STATUS_SCHEDULED,
        google_event_id="",
    ).select_related("doctor"):
        if sync_appointment_event(user, appt):
            synced_appts += 1

    synced_meds = 0
    for med in MedicineSchedule.objects.filter(
        user=user,
        is_active=True,
        google_event_id="",
    ):
        if sync_medicine_event(user, med):
            if not med.taken and med.status == "Pending":
                med.status = "Synced"
                med.save(update_fields=["status"])
            synced_meds += 1

    return synced_appts, synced_meds
