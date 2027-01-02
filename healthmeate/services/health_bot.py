import logging
import re
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from ..models import Appointment, HealthReport, MedicineSchedule, Notification
from . import gemini_api, groq_api
from .doctor_chat import doctor_reply
from .symptom_assessment import assessment_turn
from .google_calendar import delete_appointment_event, sync_medicine_event
from .health_data import active_medicines, compute_weekly_stats, upcoming_appointments


logger = logging.getLogger(__name__)


def _format_symptom_guidance(symptoms_text: str, duration_text: str) -> str:
    """Build tailored, structured wellness guidance for the user's reported symptoms."""
    combined = f"{symptoms_text} {duration_text}".lower()

    tips = [
        "Stay hydrated with water, warm fluids, or oral rehydration solution.",
        "Get adequate rest and avoid strenuous exertion while recovering.",
    ]
    if any(w in combined for w in ("fever", "temperature", "chills")):
        tips.append("Monitor your temperature every 4–6 hours and wear light, breathable clothing.")
    if any(w in combined for w in ("headache", "migraine", "dizzy")):
        tips.append("Rest in a quiet, dimly lit room and reduce screen exposure.")
    if any(w in combined for w in ("cough", "throat", "cold", "congestion")):
        tips.append("Try warm salt-water gargles or steam inhalation to soothe airways.")
    if any(w in combined for w in ("stomach", "nausea", "acidity", "vomit", "digest")):
        tips.append("Eat light, bland meals (rice, toast, bananas) and avoid spicy or oily food.")

    urgent_note = (
        "Seek prompt medical care if you experience high fever (>102°F), chest pain, "
        "shortness of breath, or severe worsening."
    )

    tips_formatted = "\n".join(f"• {t}" for t in tips[:4])
    return (
        f"Thank you for sharing those details. Based on your symptoms ({symptoms_text.strip()}) "
        f"and timeline ({duration_text.strip()}):\n\n"
        f"**Recommended Care Steps:**\n{tips_formatted}\n\n"
        f"**When to Seek Care:**\n{urgent_note}\n\n"
        "This is general information. I can’t diagnose symptoms."
    )


def _schedule_reply(user, prompt, *, appointments=True, medicines=False, previous=None):
    # Carry forward query filters only. Resolve records again on every turn.
    previous = previous or {}
    day_word = re.search(r"\b(today|tomorrow)\b", prompt)
    period = day_word.group() if day_word else previous.get("period")
    tomorrow = period == "tomorrow"
    day = timezone.localdate() + timezone.timedelta(days=int(tomorrow))
    label = "tomorrow" if tomorrow else "today"
    lines = []
    data = {"period": period}
    suggestions = ["What about today?" if tomorrow else "What about tomorrow?"]
    pending = not tomorrow and ("pending" in prompt or previous.get("pending", False))
    count_only = "how many" in prompt
    if medicines:
        meds = active_medicines(user, day)
        if pending:
            meds = meds.filter(taken=False)
            data["pending"] = True
        elif not tomorrow:
            suggestions.append("Show pending reminders today")
        if count_only:
            count = meds.count()
            noun = "reminder" if count == 1 else "reminders"
            lines.append(f"• {count} {'pending ' if pending else ''}medicine {noun} for {label}.")
        else:
            lines.append(f"**Medicine reminders for {label}**")
            for med in meds:
                status = "" if tomorrow else f" — {med.status}"
                timing_note = " (default reminder time)" if med.uses_default_time else ""
                lines.append(f"• **{med.name}** ({med.dose}) at {med.time_label}{timing_note}{status}")
            if not meds:
                lines.append(f"No matching reminders for {label}.")

    if appointments:
        visits = upcoming_appointments(user)
        if period:
            visits = visits.filter(appointment_date=day)
        if medicines:
            lines.append("")
        suffix = f" {label}" if period else ""
        if count_only:
            count = visits.count()
            noun = "booking" if count == 1 else "bookings"
            lines.append(f"• {count} upcoming {noun}{suffix}.")
        elif visits:
            lines.append(f"**Upcoming bookings{suffix}**")
            for visit in visits:
                if "where" in prompt:
                    place = "Video consult" if visit.visit_type == Appointment.VISIT_VIDEO else visit.doctor.hospital
                    lines.append(f"• **{visit.doctor.name}** · {place}")
                    continue
                if "what time" in prompt or "when" in prompt:
                    lines.append(f"• **{visit.doctor.name}** · {visit.date_display} at **{visit.time_display}**")
                    continue
                lines.append(
                    f"• **{visit.doctor.name}** · {visit.date_display} at {visit.time_display}"
                    f" · {visit.visit_type} · {visit.doctor.hospital} · ₹{visit.fee_inr}"
                )
            if len(visits) == 1 and not medicines:
                data["appt_id"] = visits[0].pk
                suggestions.append("What time?" if "where" in prompt else "Where is it?")
                lines.append("\nWould you like to reschedule or cancel this appointment?")
            elif len(visits) > 1:
                lines.append("\nOpen **Dr Booking** to manage a specific visit.")
        else:
            lines.append(f"You have no upcoming bookings{suffix}.")
    topic = "schedule" if appointments and medicines else "appointment" if appointments else "reminders"
    if not count_only:
        suggestions.append("How many?")
    else:
        suggestions.append("Show me the details")
    return "\n".join(lines), {"topic": topic, "step": 1, "data": data, "suggestions": suggestions}


def generate_health_reply(
    prompt: str,
    user=None,
    state: dict | None = None,
    chat_history: list | None = None,
) -> tuple[str, dict]:
    """
    Structured, stateful healthcare assistant.
    Returns (reply_text, updated_state) so multi-turn flows stay logical and never repeat blindly.
    """
    state = dict(state or {"topic": None, "step": 0, "data": {}})
    topic = state.get("topic")
    step = int(state.get("step", 0))
    data = dict(state.get("data") or {})

    clean_prompt = prompt.strip()
    lowered = clean_prompt.lower()

    assessment = assessment_turn(clean_prompt, state)
    if assessment:
        return assessment

    # Only explicit commands can add reminders.
    med_match = re.match(
        r"^(?:add\s+(?:medicine|alarm|reminder)|remind\s+me\s+to\s+take)\s+(.+?)(?:\s+at\s+(\d{1,2}:\d{2}\s*(?:am|pm)?))?$",
        clean_prompt,
        re.IGNORECASE,
    )
    if med_match and user and user.is_authenticated:
        med_name = med_match.group(1).strip()
        time_label = (med_match.group(2) or "08:00 AM").strip().upper()
        if med_name:
            med = MedicineSchedule.objects.create(
                user=user,
                name=med_name[:150],
                dose="Chat Reminder",
                time_label=time_label[:30],
                instructions="Added via AI Health Bot",
                status="Pending",
                taken=False,
                is_active=True,
                source="ai_bot",
                sort_order=MedicineSchedule.objects.filter(user=user).count() + 1,
            )
            synced = sync_medicine_event(user, med)
            Notification.objects.create(
                user=user,
                title="Medicine Reminder Added",
                message=f"{med_name} scheduled for {time_label}",
                category="medicine",
            )
            cal_note = " and synced to your personal Google Calendar with native notifications" if synced else ""
            return (
                f"Done! I've added **{med_name}** at **{time_label}** to your Medicine Schedule{cal_note}. "
                "You can view or check it off on your Dashboard.",
                {"topic": "reminders"},
            )

    # Resolve account questions locally before calling Groq.
    if lowered in ("never mind", "change topic"):
        return "What would you like to discuss next?", {}
    if "upload prescription" in lowered:
        return (
            "Drop one image or PDF in the chat or use the paperclip, then send it. "
            "Include the start date and clock times. Supported frequencies can fill in missing clock times. "
            "Review the preview and click Confirm to save reminders and sync your connected calendar.",
            {"topic": "prescription"},
        )
    if topic == "appointment" and lowered.rstrip(".!") in {
        "cancel", "cancel it", "cancel this appointment", "cancel my appointment",
        "delete", "remove", "cancel appointment", "cancel this booking", "cancel my booking",
    }:
        if not data.get("appt_id"):
            return "Please select the visit to cancel on **Dr Booking**.", {}
        with transaction.atomic():
            appt = upcoming_appointments(user).select_for_update().filter(pk=data["appt_id"]).first()
            if not appt:
                return "That appointment is no longer upcoming. Ask me for your latest bookings.", {}
            appt.status = Appointment.STATUS_CANCELLED
            appt.save(update_fields=["status"])
        delete_appointment_event(user, appt)
        return f"Your appointment with **{appt.doctor.name}** on {appt.date_display} has been cancelled.", {"topic": "appointment"}

    managing = lowered in ("book or manage doctor appointment", "book doctor", "manage appointment")
    if managing and upcoming_appointments(user).exists():
        return _schedule_reply(user, lowered)
    doctor_result = doctor_reply(user, "list available doctors" if managing else lowered, state)
    if doctor_result is not None:
        return doctor_result

    follow_up = re.search(
        r"\b(when|where|which one|how many|how much|what time|what about|and tomorrow|"
        r"today|tomorrow|pending|again|still|next|anything else|details|show me|refresh|check again|how about|what else)\b",
        lowered,
    )
    booking = bool(re.search(r"\b(bookings?|appointments?|visits?|consultations?|consults?|booked)\b", lowered))
    reminders = bool(re.search(r"\b(reminders?|alarms?|medicines?|medications?|meds|pills?|doses?)\b", lowered))
    schedule = bool(re.search(r"\bschedules?\b", lowered))
    if not lowered.startswith(("book a ", "reschedule")):
        if schedule or booking or reminders:
            if not re.search(r"\b(side effects?|safe|interactions?|should i take)\b", lowered):
                return _schedule_reply(user, lowered, appointments=booking or schedule, medicines=reminders or schedule)
        elif topic in ("appointment", "reminders", "schedule") and follow_up and not re.search(
            r"\b(reports?|symptoms?|workouts?|sleep|pain|headache|fever|cough|nausea|sick|dizzy)\b", lowered
        ):
            return _schedule_reply(
                user, lowered, appointments=topic != "reminders", medicines=topic != "appointment",
                previous=data,
            )

    if lowered.startswith(("book a ", "reschedule")):
        return (
            "Open **Dr Booking** to choose a doctor, date and time. "
            "Which specialty are you looking for?",
            {"topic": "appointment", "step": 1},
        )

    if lowered in ("view health records & reports", "view health records and reports", "view reports"):
        reports = (
            list(HealthReport.objects.filter(user=user)[:5])
            if user and user.is_authenticated
            else []
        )
        if reports:
            rep_lines = "\n".join(
                f"• **{r.name}** ({r.date_display}) — {r.provider} • Status: **{r.status}**"
                for r in reports
            )
            new_state = {"topic": "reports", "step": 1, "data": {}}
            return (
                f"Here is a summary of your recent lab & health reports:\n\n{rep_lines}\n\n"
                "Ask me about any specific report (e.g., *Blood Glucose* or *CBC*) to understand what it means, "
                "or open the **Reports** tab to download the PDF.",
                new_state,
            )
        return (
            "You haven't uploaded any lab reports yet. You can add or view PDF reports on the **Reports** page.",
            {"topic": None, "step": 0, "data": {}},
        )

    if topic == "reports" and user and user.is_authenticated:
        reports = HealthReport.objects.filter(user=user)
        report = next((r for r in reports if r.name.lower() in lowered), None)
        if not report and ("latest" in lowered or "first one" in lowered):
            report = reports.first()
        if report:
            return (
                f"**{report.name}** · {report.date_display}\n"
                f"• Provider: {report.provider}\n• Recorded status: {report.status}\n\n"
                "Which result would you like to discuss? I can explain terms, but I can’t diagnose a condition.",
                {"topic": "reports", "step": 1},
            )

    reply = groq_api.chat(clean_prompt, chat_history)
    if reply:
        return reply, {"topic": "conversation"}

    # Continue the guided symptom conversation locally if Groq is unavailable.
    if topic == "symptoms":
        if step == 1:
            # Check if user already gave duration in the same message
            has_duration = any(
                w in lowered
                for w in ("day", "days", "week", "hour", "hours", "yesterday", "today", "since")
            )
            if has_duration:
                reply = _format_symptom_guidance(clean_prompt, "as described")
                return reply, {"topic": None, "step": 0, "data": {}}

            data["symptoms"] = clean_prompt
            return (
                f"Got it — you noted: **{clean_prompt}**.\n\n"
                "**Step 2 of 2:** How long have you been experiencing this, and would you rate it as **mild, moderate, or severe**?",
                {"topic": "symptoms", "step": 2, "data": data},
            )
        if step == 2:
            symptoms_text = data.get("symptoms", "your symptoms")
            reply = _format_symptom_guidance(symptoms_text, clean_prompt)
            return reply, {"topic": None, "step": 0, "data": {}}

    if lowered.rstrip("!.") in ("hi", "hello", "hey", "good morning", "good evening"):
        name = user.first_name or "there" if user and user.is_authenticated else "there"
        return (
            f"Hello {name}! I'm your HealthMate assistant. You can ask me about symptoms, "
            "your upcoming doctor appointments, lab reports, workouts, or upload a prescription image using the 📎 icon.",
            {"topic": None, "step": 0, "data": {}},
        )

    if any(w in lowered for w in ("symptom", "fever", "headache", "cough", "pain", "cold", "sick", "nausea", "dizzy")):
        has_duration = any(w in lowered for w in ("day", "days", "week", "hour", "yesterday", "since"))
        if has_duration:
            return _format_symptom_guidance(clean_prompt, "as described"), {"topic": None, "step": 0, "data": {}}
        return (
            f"I see you're experiencing **{clean_prompt}**.\n\n"
            "How long have you had these symptoms, and are they mild, moderate, or severe?",
            {"topic": "symptoms", "step": 2, "data": {"symptoms": clean_prompt}},
        )

    if any(w in lowered for w in ("report", "glucose", "cbc", "lipid", "blood", "record")):
        reports = list(HealthReport.objects.filter(user=user)[:3]) if user and user.is_authenticated else []
        if reports:
            highlights = "\n".join(f"• **{r.name}** ({r.date_display}) — {r.status}" for r in reports)
            return (
                f"Here is your latest lab summary:\n\n{highlights}\n\n"
                "Ask me to explain any of these results, or download PDFs on the **Reports** page.",
                {"topic": "reports", "step": 1, "data": {}},
            )
        return "You can add and review your lab reports on the **Reports** page.", {"topic": None, "step": 0, "data": {}}

    if any(w in lowered for w in ("workout", "sleep", "steps", "fitness", "exercise")):
        if user and user.is_authenticated:
            stats = compute_weekly_stats(user)
            profile = getattr(user, "profile", None)
            sleep_str = profile.sleep_duration if profile else "7h 15m"
            return (
                f"You're on a **{stats['streak_days']}-day streak** with **{stats['total_minutes']}/{stats['goal_minutes']}** "
                f"active minutes this week ({stats['goal_percent']}% of goal) and **{sleep_str}** of sleep logged.",
                {"topic": None, "step": 0, "data": {}},
            )

    return (
        "I can’t reach the AI service right now. I can still check your bookings, "
        "find a doctor, or show your reminders.",
        {"topic": None, "step": 0, "data": {}},
    )


# Local notification preferences, never inferred clock times in the transcription.
_DEFAULT_CLOCKS = {
    "OD": ("08:00 AM",),
    "BD": ("08:00 AM", "08:00 PM"),
    "TID": ("08:00 AM", "01:00 PM", "08:00 PM"),
    "MORNING": ("08:00 AM",),
    "NOON": ("01:00 PM",),
    "NIGHT": ("08:00 PM",),
    "MORNING/NOON": ("08:00 AM", "01:00 PM"),
    "NOON/NIGHT": ("01:00 PM", "09:00 PM"),
    "MORNING/NIGHT": ("08:00 AM", "08:00 PM"),
    "MORNING/NOON/NIGHT": ("08:00 AM", "01:00 PM", "09:00 PM"),
    "MORNING/AFTERNOON/NIGHT": ("08:00 AM", "02:00 PM", "08:00 PM"),
}
_MANUAL_PRESET_MAP = {
    "OD": "Morning",
    "MORNING": "Morning",
    "NOON": "Noon",
    "NIGHT": "Night",
    "MORNING/NOON": "Morning & Noon",
    "NOON/NIGHT": "Noon & Night",
    "BD": "Morning & Night",
    "MORNING/NIGHT": "Morning & Night",
    "TID": "Morning, Noon, Night",
    "MORNING/NOON/NIGHT": "Morning, Noon, Night",
    "MORNING/AFTERNOON/NIGHT": "Morning, Noon, Night",
}
ALLOWED_MEAL_TIMINGS = ("Before Meal", "After Meal", "With Meal", "Any Time")
_FREQUENCY_ALIASES = {
    "QD": "OD", "DAILY": "OD", "ONCE DAILY": "OD", "ONCE A DAY": "OD",
    "BID": "BD", "TWICE DAILY": "BD", "TWICE A DAY": "BD",
    "TDS": "TID", "THREE TIMES DAILY": "TID", "THREE TIMES A DAY": "TID",
    "FOUR TIMES DAILY": "QID", "EVERY MORNING": "MORNING", "AT NIGHT": "NIGHT",
    "EVERY NIGHT": "NIGHT", "NIGHTLY": "NIGHT", "MORNING AND NIGHT": "MORNING/NIGHT",
    "MORNING & NIGHT": "MORNING/NIGHT",
    "1-0-1": "BD", "1-1-1": "TID", "1-0-0": "MORNING", "0-0-1": "NIGHT",
    "1-1-0": "MORNING/NOON", "0-1-1": "NOON/NIGHT",
    "1/0/1": "BD", "1/1/1": "TID", "BD/1-0-1": "BD", "TID/1-1-1": "TID",
}
_FREQ_PER_DAY_MAP = {1: "OD", 2: "BD", 3: "TID", 4: "QID"}


def _frequency(value):
    key = re.sub(r"\s*-\s*", "-", re.sub(r"\s*/\s*", "/", " ".join(value.upper().split())))
    if re.fullmatch(r"(?:[A-Z]\.\s*)+[A-Z]\.?", key):
        key = re.sub(r"[.\s]", "", key)
    return _FREQUENCY_ALIASES.get(key, key)


def _dayparts(value):
    """Recognize a complete daypart list, without dropping unrecognized qualifiers."""
    text = " ".join(value.upper().split())
    text = re.sub(r",\s+AND\b", " AND", text)
    parts = re.sub(r"\s*(?:,|/|&|\+|\bAND\b)\s*", "/", text)
    allowed = {
        "MORNING", "NOON", "NIGHT",
        "MORNING/NOON", "NOON/NIGHT", "MORNING/NIGHT",
        "MORNING/NOON/NIGHT", "MORNING/AFTERNOON/NIGHT",
    }
    return parts if parts in allowed else ""


def _split_frequency(value):
    """Require a recognized daily frequency and a complete, supported daypart list."""
    text = value.strip().upper()
    parts = _dayparts(text)
    if parts:
        return parts, ""
    # A frequency may contain spaces, e.g. "twice daily" or "B. D.".
    # Match the entire qualifier so unsupported conditions cannot be discarded.
    match = re.fullmatch(
        r"([A-Z. ]+?)(?:\s*\(([^()]+)\)|(?:\s*[-:]\s*|\s+)((?:AT |IN THE )?(?:MORNING|NIGHT)\b.*))",
        text,
    )
    if match:
        base = _frequency(match[1])
        qualifier = (match[2] or match[3]).strip()
        if qualifier in {"AT NIGHT", "IN THE MORNING"}:
            qualifier = qualifier.split()[-1]
        parts = _dayparts(qualifier)
        if base in {"OD", "BD", "TID"} and parts:
            return base, parts
    return _frequency(text), ""


def _reminder_slots(frequency, slots, instructions, qualifier=""):
    """Return (clock, defaulted) pairs. Never fill gaps in a partial clock list."""
    if slots is None or slots == "":
        slots = []
    if isinstance(slots, str):
        slots = [slots]
    if not isinstance(slots, list) or len(slots) > 4 or not all(isinstance(v, str) for v in slots):
        return []
    if not any(slot.strip() for slot in slots):
        slots = []
    defaults = _DEFAULT_CLOCKS.get(frequency, ())
    count = 4 if frequency == "QID" else len(defaults)
    if frequency and not count:
        return []
    if qualifier and len(_DEFAULT_CLOCKS[qualifier]) != count:
        return []
    listed_parts = _dayparts("/".join(slots))
    if slots and not listed_parts:
        clocks = [prescription_time(slot) for slot in slots]
        if not all(clocks) or len(set(clocks)) != len(clocks) or (count and len(clocks) > count):
            return []
        return [(clock, False) for clock in clocks] + [("", False)] * max(0, count - len(clocks))

    # More specific dayparts take precedence over generic daily frequencies.
    mentioned = re.findall(r"\b(MORNING|AFTERNOON|NOON|NIGHT)\b", instructions.upper())
    directed_parts = _dayparts("/".join(mentioned))
    if mentioned and not directed_parts:
        return []
    sources = {p for p in (listed_parts, directed_parts, qualifier, _dayparts(frequency)) if p}
    if len(sources) > 1:
        return []
    if sources:
        defaults = _DEFAULT_CLOCKS[sources.pop()]
        if count and len(defaults) != count:
            return []
    if re.search(r"\b(every\s+\d+|q\d+h|bedtime|hours?|evening)\b", instructions, re.I):
        return []
    if defaults:
        return [(clock, True) for clock in defaults]
    return [("", False)] * count


def prescription_time(value):
    """Canonicalize explicit clocks. Never substitute a default alarm time."""
    if not isinstance(value, str):
        return ""
    raw = value.strip().upper()
    if re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", raw):
        fmt = "%H:%M"
    elif re.fullmatch(r"(?:0?[1-9]|1[0-2])(?::[0-5][0-9])?\s*[AP]M", raw):
        raw = "".join(raw.split())
        fmt = "%I:%M%p" if ":" in raw else "%I%p"
    else:
        return ""
    return datetime.strptime(raw, fmt).strftime("%I:%M %p")


_MEAL_ALIASES = {
    "AC": "Before Meal",
    "BEFORE FOOD": "Before Meal",
    "BEFORE MEAL": "Before Meal",
    "BEFORE MEALS": "Before Meal",
    "PC": "After Meal",
    "AFTER FOOD": "After Meal",
    "AFTER MEAL": "After Meal",
    "AFTER MEALS": "After Meal",
    "WITH FOOD": "With Meal",
    "WITH MEAL": "With Meal",
    "WITH MEALS": "With Meal",
    "ANY TIME": "Any Time",
    "ANYTIME": "Any Time",
}


def _normalize_meal_timing(value: str) -> str:
    key = " ".join((value or "").upper().split())
    return _MEAL_ALIASES.get(key, "")


def _normalize_prescription_entries(raw_entries: list) -> list[dict]:
    """Validate the whole course before expanding daily slots into reminders."""
    if not isinstance(raw_entries, list) or not 1 <= len(raw_entries) <= 8:
        return []
    items = []
    seen_names = set()
    for entry in raw_entries:
        if not isinstance(entry, dict) or entry.get("unclear", False) is not False or entry.get("unclear_note"):
            logger.warning("Prescription preview rejected: malformed or ambiguous entry")
            return []
        entry = entry.copy()
        for alternate, canonical in (("medication_name", "name"), ("medicine_name", "name"),
                                     ("medication", "name"), ("dose", "dosage"),
                                     ("times", "timing_slots"), ("timings", "timing_slots")):
            if alternate in entry:
                if canonical in entry and entry[canonical] != entry[alternate]:
                    return []
                entry[canonical] = entry[alternate]
        if any(entry.get(k) is not None and not isinstance(entry[k], str)
               for k in ("name", "dosage", "form", "frequency", "meal_timing", "instructions", "start_date", "timezone")):
            return []
        freq_per_day = entry.get("frequency_per_day")
        if freq_per_day is not None and (type(freq_per_day) is not int or not 1 <= freq_per_day <= 4):
            return []
        tz_raw = (entry.get("timezone") or "").strip()
        if tz_raw:
            try:
                ZoneInfo(tz_raw)
            except (ZoneInfoNotFoundError, ValueError):
                return []
        tz_name = tz_raw or getattr(settings, "TIME_ZONE", "Asia/Kolkata")
        name = (entry.get("name") or "").strip()
        dosage = (entry.get("dosage") or "").strip()
        form = (entry.get("form") or "").strip()
        if not dosage or dosage.casefold() in {"unknown", "null", "n/a", "unclear", "?"}:
            return []
        if form and form.casefold() not in dosage.casefold() and len(f"{dosage} {form}") <= 80:
            dosage = f"{dosage} {form}".strip()
        raw_freq = (entry.get("frequency") or "").strip()
        if not raw_freq and freq_per_day:
            raw_freq = _FREQ_PER_DAY_MAP[freq_per_day]
        frequency, qualifier = _split_frequency(raw_freq)
        instructions = (entry.get("instructions") or "").strip()
        meal_label = _normalize_meal_timing(entry.get("meal_timing") or "")
        if meal_label and meal_label.casefold() not in instructions.casefold():
            combined_instr = f"{meal_label} · {instructions}" if instructions else meal_label
            if len(combined_instr) <= 200:
                instructions = combined_instr
        if not 1 <= len(name) <= 150 or not 1 <= len(dosage) <= 80 or len(instructions) > 200:
            return []
        if name.casefold() in {"unknown", "null", "n/a", "unclear", "?"}:
            return []
        # Multiple courses of the same drug can indicate a taper or a duplicate page.
        if name.casefold() in seen_names:
            return []
        seen_names.add(name.casefold())
        if re.search(r"\b(prn|sos|as needed|if needed|only if|as required|when required|weekly|alternate|every other|taper)\b", instructions, re.I):
            return []
        if frequency == "OD" and re.search(r"\b(eyes?|ophthalmic|drops?)\b", f"{name} {dosage} {instructions}", re.I):
            return []
        duration = entry.get("duration_days")
        if duration is None:
            duration = entry.get("duration")
        if isinstance(duration, str):
            match = re.fullmatch(r"(\d{1,2})(?:\s*(days?|weeks?))?", duration.strip(), re.I)
            if not match:
                return []
            duration = int(match[1]) * (7 if (match[2] or "").lower().startswith("week") else 1)
        if duration is not None and (type(duration) is not int or not 1 <= duration <= 90):
            return []
        try:
            raw_start = (entry.get("start_date") or "").strip()
            start = date.fromisoformat(raw_start) if raw_start else None
            end = start + timezone.timedelta(days=duration - 1) if start and duration else None
        except (ValueError, OverflowError):
            return []
        if end and end < timezone.localdate(timezone=ZoneInfo(tz_name)):
            logger.warning("Prescription preview rejected: expired course")
            return []
        slots = entry.get("timing_slots")
        if not frequency:
            # A daypart may be transcribed into the slot list instead of frequency.
            if isinstance(slots, list) and slots and all(isinstance(v, str) for v in slots):
                daypart = "/".join(_frequency(v) for v in slots)
            else:
                daypart = _frequency(instructions)
            if daypart in {"MORNING", "NIGHT", "MORNING/NIGHT"}:
                frequency = daypart
        reminders = _reminder_slots(frequency, slots, instructions, qualifier)
        if not reminders:
            logger.warning("Prescription preview rejected: unsupported or inconsistent timing")
            return []
        if freq_per_day is not None and len(reminders) != freq_per_day:
            logger.warning("Prescription preview rejected: frequency_per_day mismatch")
            return []
        if qualifier:
            frequency = f"{frequency} ({qualifier.lower()})"
        entry_defaulted = bool(entry.get("uses_default_time"))
        entry_fallback = bool(entry.get("fallback_applied"))
        all_timings = [
            datetime.strptime(c, "%I:%M %p").strftime("%H:%M") for c, _ in reminders if c
        ]
        for clock, defaulted in reminders:
            is_default = defaulted or entry_defaulted
            hhmm = datetime.strptime(clock, "%I:%M %p").strftime("%H:%M") if clock else ""
            details = " • ".join(filter(None, (dosage, frequency, instructions, clock or "Time required")))
            missing = [label for label, value in (("start date", start), ("duration", duration),
                                                   ("alarm time", clock)) if not value]
            if duration:
                details += f" ({duration} {'day' if duration == 1 else 'days'})"
            items.append({
                "name": name, "dose": dosage, "dosage": dosage, "frequency": frequency,
                "frequency_per_day": len(reminders),
                "timing": hhmm, "timings": list(all_timings),
                "time_label": clock, "uses_default_time": is_default,
                "fallback_applied": entry_fallback,
                "original_frequency": entry.get("original_frequency", ""),
                "duration_days": duration,
                "start_date": start.isoformat() if start else "", "end_date": end.isoformat() if end else "",
                "timezone": tz_name,
                "instructions": instructions, "unclear": bool(missing),
                "unclear_note": "Missing " + ", ".join(missing) if missing else "",
                "details": details,
            })
    return items


def _as_needed(entry):
    directions = f"{entry.get('frequency', '')} {entry.get('instructions', '')}"
    return bool(re.search(r"\b(p\.?\s*r\.?\s*n|sos|as needed|if needed|only if|as required|when required)\b", directions, re.I))


def normalize_prescription_schedule(medicines):
    """Normalize a whole transcription for preview. Never propose recurring PRN doses."""
    if not isinstance(medicines, list) or not 1 <= len(medicines) <= 8:
        return []
    daily = []
    for medicine in medicines:
        if not isinstance(medicine, dict):
            return []
        if not _as_needed(medicine):
            daily.append(gemini_api.normalize_schedule_item(medicine))
    rows = _normalize_prescription_entries(daily)
    if rows:
        try:
            validate_prescription_schedule(rows)
        except ValidationError:
            logger.warning("Prescription preview failed schedule validation")
            return []
    return rows


def validate_prescription_schedule(rows):
    """Validate every expanded reminder without changing a schedule after review."""
    error = ValidationError("Check each medication, frequency, time and course date before confirming.")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise error
    groups = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("unclear") is not False or row.get("unclear_note"):
            raise error
        for key, limit in (("name", 150), ("dosage", 80), ("instructions", 200)):
            value = row.get(key)
            if not isinstance(value, str) or len(value) > limit or (key != "instructions" and not value.strip()):
                raise error
        if row.get("dose") != row["dosage"] or _as_needed(row):
            raise error
        count, clocks = row.get("frequency_per_day"), row.get("timings")
        if (type(count) is not int or not 1 <= count <= 4 or not isinstance(clocks, list)
                or len(clocks) != count or not isinstance(row.get("frequency"), str)):
            raise error
        if any(not isinstance(t, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t) for t in clocks):
            raise error
        frequency, qualifier = _split_frequency(row["frequency"])
        expected = 4 if frequency == "QID" else len(_DEFAULT_CLOCKS.get(frequency, ()))
        if (expected != count or (qualifier and len(_DEFAULT_CLOCKS[qualifier]) != count)
                or len(set(clocks)) != count or row.get("timing") not in clocks
                or prescription_time(row["timing"]) != row.get("time_label")):
            raise error
        days = row.get("duration_days")
        if type(days) is not int or not 1 <= days <= 90:
            raise error
        try:
            zone = ZoneInfo(row["timezone"])
            start = date.fromisoformat(row["start_date"])
            end = start + timezone.timedelta(days=days - 1)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise error from exc
        if (start.isoformat() != row["start_date"] or end.isoformat() != row.get("end_date")
                or end < timezone.localdate(timezone=zone)):
            raise error
        groups.setdefault(row["name"].casefold(), []).append(row)
    if len(groups) > 8:
        raise error
    for group in groups.values():
        times = [entry["timing"] for entry in group]
        for entry in group:
            if entry["timings"] != times or any(entry[k] != group[0][k] for k in (
                "dosage", "frequency", "duration_days", "start_date", "timezone",
            )):
                raise error


def extract_prescription_items(file_path: Path):
    """Keep PRN medicines visible for review, separate from recurring reminders."""
    medicines = gemini_api.read_prescription(file_path)
    excluded = []
    for entry in medicines:
        if isinstance(entry, dict) and _as_needed(entry):
            name = entry.get("name") or entry.get("medication_name")
            excluded.append(name[:150] if isinstance(name, str) else "As-needed medication")
    return normalize_prescription_schedule(medicines), excluded


def manual_schedule_rows(items):
    """Group a partial scan's reminder slots into one editable row per medicine."""
    today_iso = timezone.localdate().isoformat()
    rows = {}
    for item in items:
        raw_freq = item["frequency"].split(" (")[0].strip().upper()
        preset = "QID" if raw_freq == "QID" else _MANUAL_PRESET_MAP.get(raw_freq, "")
        instr = item["instructions"]
        meal_timing = "Any Time"
        for option in ALLOWED_MEAL_TIMINGS:
            if instr.lower().startswith(option.lower()):
                meal_timing = option
                instr = instr[len(option):].lstrip(" ·")
                break
        row = rows.setdefault(item["name"], {
            "name": item["name"], "dosage": item["dosage"], "instructions": instr,
            "meal_timing": meal_timing,
            "start_date": item["start_date"] or today_iso, "duration_days": item["duration_days"],
            "frequency": preset, "times": [],
        })
        clock = item["time_label"]
        row["times"].append(datetime.strptime(clock, "%I:%M %p").strftime("%H:%M") if clock else "")
    return list(rows.values()) or [{
        "name": "", "dosage": "", "frequency": "", "meal_timing": "Any Time",
        "start_date": today_iso, "duration_days": "", "instructions": "", "times": [],
    }]


def manual_schedule_items(data):
    """Only accept complete, explicit clock lists on final submission."""
    fields = ("name", "dosage", "frequency", "start_date", "duration_days", "instructions")
    count = len(data.getlist("name"))
    if not 1 <= count <= 8 or any(len(data.getlist(key)) != count for key in fields):
        return []
    meal_timings = data.getlist("meal_timing")
    if meal_timings and len(meal_timings) != count:
        return []
    entries = []
    for index in range(count):
        entry = {key: data.getlist(key)[index].strip() for key in fields}
        times = data.getlist(f"time_{index}")
        if not times or not all(prescription_time(value) for value in times):
            return []
        if not entry["frequency"] or not re.fullmatch(r"[1-9][0-9]?", entry["duration_days"]):
            return []
        meal = meal_timings[index].strip() if meal_timings else ""
        if meal and meal not in ALLOWED_MEAL_TIMINGS:
            return []
        extra = entry["instructions"]
        combined = f"{meal} · {extra}" if (meal and extra) else (meal or extra)
        if len(combined) > 200:
            return []
        entry["instructions"] = combined
        entry["timing_slots"] = times
        entries.append(entry)
    items = _normalize_prescription_entries(entries)
    return [] if any(item["unclear"] for item in items) else items
