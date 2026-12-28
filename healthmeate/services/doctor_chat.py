"""Doctor selection and live availability for chat. Only references go in session state."""
import re
from datetime import date, time, timedelta

from django.db import transaction
from django.utils import timezone

from ..models import Appointment, Doctor, Notification
from .google_calendar import sync_appointment_event


def _on_duty(doctor, day):
    weekdays = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    days = re.findall(r"mon|tue|wed|thu|fri|sat|sun", doctor.available_days.lower())
    if len(days) == 2 and re.search(r"[-–—]| to ", doctor.available_days):
        start, end = (weekdays.index(d) for d in days)
        return (day.weekday() - start) % 7 <= (end - start) % 7
    return weekdays[day.weekday()] in days


def _first_open_slot(doctor, day, requested=None):
    now = timezone.localtime()
    if day < now.date() or not _on_duty(doctor, day):
        return None
    taken = set(Appointment.objects.filter(doctor=doctor, appointment_date=day)
                .exclude(status=Appointment.STATUS_CANCELLED).values_list("appointment_time", flat=True))
    for value in sorted(doctor.available_slots.split(","), key=str.strip):
        try:
            slot = time.fromisoformat(value.strip())
        except ValueError:
            continue
        if requested and slot != requested:
            continue
        if slot not in taken and (day > now.date() or slot > now.time()):
            return slot
    return None


def _confirm(user, data):
    with transaction.atomic():
        doctor = Doctor.objects.select_for_update().filter(
            pk=data["doctor_id"], status=Doctor.STATUS_AVAILABLE,
        ).first()
        day = date.fromisoformat(data["date"])
        slot = _first_open_slot(doctor, day, time.fromisoformat(data["time"])) if doctor else None
        if not slot or doctor.fee_inr != data["fee"]:
            return "That slot has changed. Please check availability again.", {
                "topic": "doctors", "data": {"doctor_id": data["doctor_id"]},
                "suggestions": ["Check availability"],
            }
        visit = Appointment.objects.create(
            user=user, doctor=doctor, appointment_date=day, appointment_time=slot,
            visit_type=Appointment.VISIT_VIDEO, fee_inr=doctor.fee_inr, reason="Booked via AI Health Bot",
        )
        visit.meeting_id = f"HM-{doctor.location[:5].upper()}-{1000 + visit.pk}"
        visit.save(update_fields=["meeting_id"])
        Notification.objects.create(user=user, title="Appointment Confirmed", category="appointment",
                                    message=f"{doctor.name} • {visit.date_display} at {visit.time_display}")
    sync_appointment_event(user, visit)
    return (
        f"Your video visit with **{doctor.name}** is confirmed for {visit.date_display} at {visit.time_display}.",
        {"topic": "appointment", "data": {"appt_id": visit.pk}, "suggestions": ["Upcoming bookings"]},
    )


def doctor_reply(user, prompt, state):
    """Return None when this turn belongs to another tool or the general conversation."""
    active = state.get("topic") == "doctors"
    data = state.get("data", {}) if active else {}
    if prompt in ("confirm booking", "confirm appointment") and data.get("time"):
        return _confirm(user, data)
    if active and prompt in ("no", "cancel", "never mind"):
        return "No new appointment was made.", {}
    if re.search(r"\b(upcoming|my bookings|my appointments|reminders|reports|symptoms)\b", prompt):
        return None
    listing = re.search(r"\b(doctors|specialists|physicians|available doctor|doctor availability|doctor list|find a doctor|book a doctor|book doctor|book an appointment|book another specialist)\b", prompt)
    follow = re.search(r"\b(available|availability|slots?|when|what time|today|tomorrow|book|booking|yes|where|fee|cost|which one|first|second|third|fourth|last|details|schedule|confirm)\b", prompt)
    if not (listing or active or re.search(r"\bdr\.?\s|\b(cardiologist|dermatologist|pediatrician|neurologist|gynecologist|orthopedic)\b", prompt)):
        return None

    doctors = list(Doctor.objects.filter(status=Doctor.STATUS_AVAILABLE))
    by_id = {doc.pk: doc for doc in doctors}
    words = set(re.findall(r"[a-z]+", prompt))
    matches = [doc for doc in doctors if words.intersection(
        word for word in re.findall(r"[a-z]+", (doc.name + " " + doc.specialty).lower()) if len(word) > 2
    )]
    ids = data.get("doctor_ids", [])
    selected = None
    order = {"first": 0, "second": 1, "third": 2, "fourth": 3, "last": -1}
    index = next((i for word, i in order.items() if word in words), None)
    if prompt.strip(".") in ("1", "2", "3", "4"):
        index = int(prompt.strip(".")) - 1
    if len(matches) == 1:
        selected = matches[0].pk
    elif ids and index is not None:
        if index >= len(ids):
            return "Which doctor did you mean? Choose one by name.", state
        selected = ids[index]
    elif active and ids and follow and not listing and not matches:
        return "Which doctor should I check? Tap a name or tell me their number in the list.", state
    elif listing or matches:
        options = (matches or doctors)[:4]
        if not options:
            return "No doctors are currently listed as available. Check **Dr Booking** later.", {}
        lines = [f"{i}. **{doc.name}** · {doc.specialty} · ₹{doc.fee_inr}" for i, doc in enumerate(options, 1)]
        return (
            "Here are the available doctors.\n\n" + "\n".join(lines)
            + "\n\nWhose availability should I check? Choose a name or say “the second one”.",
            {"topic": "doctors", "data": {"doctor_ids": [doc.pk for doc in options]},
             "suggestions": [doc.name for doc in options]},
        )
    elif active and follow:
        selected = data.get("doctor_id")
    if not selected:
        if re.search(r"\bdr\.?\s", prompt):
            return "I couldn’t find that doctor in the available directory.", {
                "topic": "doctors", "suggestions": ["List available doctors"],
            }
        return None
    doctor = by_id.get(selected)
    if not doctor:
        return "That doctor is no longer available. Would you like to see other doctors?", {
            "suggestions": ["List available doctors"],
        }

    next_state = {"topic": "doctors", "data": {"doctor_id": doctor.pk},
                  "suggestions": ["Check availability", "What about tomorrow?"]}
    if not re.search(r"\b(availability|available|slots?|when|today|tomorrow|book|booking|yes|what time|schedule)\b", prompt):
        return (
            f"**{doctor.name}** · {doctor.specialty}\n• {doctor.hospital}\n• Fee ₹{doctor.fee_inr}\n\n"
            "Would you like me to check the next available video visit?",
            next_state,
        )
    today = timezone.localdate()
    offsets = [1] if "tomorrow" in prompt else [0] if "today" in prompt else range(8)
    for offset in offsets:
        day = today + timedelta(days=offset)
        slot = _first_open_slot(doctor, day)
        if slot:
            next_state["data"].update(date=day.isoformat(), time=slot.isoformat(), fee=doctor.fee_inr)
            next_state["suggestions"] = ["Confirm booking", "List available doctors"]
            return (
                f"**{doctor.name}** has a video slot on **{day:%d %b %Y} at {slot:%I:%M %p}** "
                f"for ₹{doctor.fee_inr}.\n\nChoose **Confirm booking** to reserve it.",
                next_state,
            )
    return f"I couldn’t find an open slot for **{doctor.name}** in that period. Try another day.", next_state
