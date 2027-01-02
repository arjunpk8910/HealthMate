from datetime import datetime, time, timedelta, timezone as dt_timezone
import json
import logging
import re
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.utils import timezone

from ..models import Appointment, MedicineSchedule, UserProfile

logger = logging.getLogger(__name__)

GOOGLE_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"


CALENDAR_WRITE_SCOPES = {GOOGLE_CALENDAR_SCOPE, "https://www.googleapis.com/auth/calendar"}
API_DISABLED = (
    "The Google Calendar API is disabled for HealthMate. "
    "Ask the project administrator to enable it, then select Retry Calendar Sync."
)
RECONNECT = "Reconnect Google Calendar and allow event editing, then retry sync."
CLIENT_CONFIG = "Ask the HealthMate administrator to check the Google OAuth client settings."


def _calendar_failure(exc, issues=None):
    """Report actionable batch-wide failures without logging tokens or event data."""
    status = getattr(getattr(exc, "resp", None), "status", None)
    reasons = set()
    try:
        error = json.loads(getattr(exc, "content", b"{}"))["error"]
        for key in ("errors", "details"):
            for item in error.get(key, []):
                reasons.add(item.get("reason"))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass
    for arg in exc.args:
        if isinstance(arg, dict) and isinstance(arg.get("error"), str):
            reasons.add(arg["error"])
    issue = None
    if reasons & {"accessNotConfigured", "SERVICE_DISABLED"}:
        issue = API_DISABLED
    elif reasons & {"invalid_client", "unauthorized_client"}:
        issue = CLIENT_CONFIG
    elif status == 401 or reasons & {
        "invalid_grant", "invalid_scope", "insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
    }:
        issue = RECONNECT
    logger.warning("Calendar sync failed (%s, status=%s): %s", type(exc).__name__, status,
                   issue or "Request unsuccessful")
    if issues is not None and issue:
        issues.append(issue)


def _parse_time_label(time_label: str) -> time | None:
    """Parse common time strings like '08:00 AM', '2:30 PM', or '14:30'."""
    raw = (time_label or "").strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
    return None


def _build_medicine_rrule(med, start_date, duration_days: int | None = None) -> list[str]:
    """Build an RFC 5545 RRULE so Google Calendar repeats daily alarms for COUNT days."""
    if isinstance(duration_days, int) and not isinstance(duration_days, bool) and duration_days >= 1:
        days = duration_days
    elif med.end_date and med.end_date >= start_date:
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


def _get_calendar_service(user, issues=None):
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
        if issues is not None:
            issues.append(CLIENT_CONFIG)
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
            # Refresh the original grant, including users who granted full calendar access.
            expiry=expiry,
        )

        if not creds.valid and not creds.refresh_token:
            if issues is not None:
                issues.append(RECONNECT)
            return None
        if not creds.valid or (expiry is None and creds.refresh_token):
            creds.refresh(GoogleAuthRequest())
            profile.google_access_token = creds.token or ""
            profile.google_refresh_token = creds.refresh_token or profile.google_refresh_token
            if creds.expiry:
                profile.google_token_expiry = (
                    timezone.make_aware(creds.expiry, dt_timezone.utc)
                    if timezone.is_naive(creds.expiry)
                    else creds.expiry
                )
            profile.save(update_fields=["google_access_token", "google_refresh_token", "google_token_expiry"])

        return build("calendar", "v3", credentials=creds, cache_discovery=False)
    except Exception as exc:
        _calendar_failure(exc, issues)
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
    try:
        created = service.events().insert(calendarId="primary", body=body).execute()
    except Exception as exc:
        # An earlier insert may have succeeded before a timeout or a local save failure.
        if not body.get("id") or getattr(getattr(exc, "resp", None), "status", None) != 409:
            raise
        created = service.events().get(calendarId="primary", eventId=body["id"]).execute()
        if created.get("id") != body["id"] or created.get("status") == "cancelled":
            raise
    return created.get("id", "")


def _resolve_timezone(time_zone: str | None = None) -> str:
    default_tz = getattr(settings, "TIME_ZONE", "Asia/Kolkata")
    candidate = (time_zone or "").strip()
    if not candidate:
        return default_tz
    try:
        ZoneInfo(candidate)
        return candidate
    except (ZoneInfoNotFoundError, ValueError):
        return default_tz


def sync_medicine_event(user, med, time_zone: str | None = None, duration_days: int | None = None,
                        *, issues=None, service=None, manual_sync=False) -> bool:
    """Create or update a recurring Google Calendar event with a 0-min native reminder in the user's primary calendar."""
    tz_name = _resolve_timezone(time_zone or med.time_zone or timezone.get_current_timezone_name())
    zone = ZoneInfo(tz_name)
    parsed_time = _parse_time_label(med.time_label)
    if parsed_time is None:
        return False
    if med.source == "prescription":
        # Reconnect and retry can reach this service without a live preview.
        if not med.start_date or not med.end_date or med.end_date < timezone.localdate(timezone=zone):
            return False
        days = (med.end_date - med.start_date).days + 1
        if not 1 <= days <= 90 or (duration_days is not None and duration_days != days):
            return False
        duration_days = days
    target_date = med.start_date or timezone.localdate(timezone=zone)
    start_dt = datetime.combine(target_date, parsed_time, tzinfo=zone)
    try:
        end_dt = start_dt + timedelta(minutes=15)
    except OverflowError:
        return False
    if service is None:
        service = _get_calendar_service(user, issues)
    if service is None:
        return False

    status_prefix = "✓ Taken" if med.taken else "💊 Medicine Alarm"
    if med.uses_default_time:
        status_prefix += " (default reminder time)"
    summary = f"{med.name} ({med.dose})"
    if not manual_sync:
        summary = f"{status_prefix}: {summary}"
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
        "start": {"dateTime": start_dt.isoformat(timespec="seconds"), "timeZone": tz_name},
        "end": {"dateTime": end_dt.isoformat(timespec="seconds"), "timeZone": tz_name},
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": 0},
            ],
        },
        "recurrence": _build_medicine_rrule(med, target_date, duration_days=duration_days),
    }

    if med.pk:
        body["extendedProperties"] = {
            "private": {"healthmateReminderId": str(med.pk)},
        }

    if not med.google_event_id and med.pk:
        # Provider-side idempotency across dashboard, prescription and automatic inserts.
        key = f"healthmate:medicine:{med.user_id}:{med.pk}:{med.created_at.isoformat()}"
        body["id"] = uuid5(NAMESPACE_URL, key).hex

    try:
        event_id = _upsert_calendar_event(service, med.google_event_id, body)
        if not event_id:
            return False
        med.google_event_id = event_id
        med.synced_to_calendar = True
        med.time_zone = tz_name
        med.save(update_fields=["google_event_id", "synced_to_calendar", "time_zone"])
        return True
    except Exception as exc:
        _calendar_failure(exc, issues)
        return False


def sync_pending_medicines(user, browser_zone=""):
    """Explicit, user-initiated sync of saved doses. Never include chat previews."""
    result = {"success": False, "synced": 0, "skipped": 0, "failed": 0, "errors": []}
    if not has_google_calendar_tokens(user):
        result["errors"].append("Connect or resume Google Calendar before syncing.")
        return result, 401

    fallback = _resolve_timezone(browser_zone or timezone.get_current_timezone_name())
    pending = []
    medicines = MedicineSchedule.objects.filter(user=user, is_active=True, taken=False,
                                               status__in=["Pending", "Synced"])
    for med in medicines:
        zone = _resolve_timezone(med.time_zone or fallback)
        if med.end_date and med.end_date < timezone.localdate(timezone=ZoneInfo(zone)):
            continue
        if med.google_event_id or med.synced_to_calendar or med.status == "Synced":
            result["skipped"] += 1
        else:
            pending.append((med, zone))
    if not pending:
        result["success"] = True
        return result, 200

    issues = result["errors"]
    service = _get_calendar_service(user, issues)
    if service is None:
        if not issues:
            issues.append("Calendar is unavailable. Please try again later.")
        result["failed"] = len(pending)
        return result, 401 if RECONNECT in issues else 502

    for index, (med, zone) in enumerate(pending):
        if sync_medicine_event(user, med, time_zone=zone, service=service, issues=issues, manual_sync=True):
            MedicineSchedule.objects.filter(pk=med.pk, user=user, taken=False, status="Pending").update(status="Synced")
            result["synced"] += 1
        elif issues:
            # Account-wide failures also block every remaining insert.
            result["failed"] += len(pending) - index
            break
        else:
            result["failed"] += 1
    if result["failed"] and not issues:
        issues.append("Check the remaining reminder dates and times, then retry.")
    result["success"] = result["failed"] == 0
    return result, 401 if RECONNECT in issues else 200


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
    """Prescription events require confirmation or an explicit sync from a saved card."""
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
    ).exclude(source="prescription"):
        if sync_medicine_event(user, med):
            if not med.taken and med.status == "Pending":
                med.status = "Synced"
                med.save(update_fields=["status"])
            synced_meds += 1

    return synced_appts, synced_meds
