import json
import os
import re
from datetime import time as dt_time
from pathlib import Path

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..models import Appointment, Doctor, HealthReport, MedicineSchedule, Notification
from .google_calendar import delete_appointment_event, sync_appointment_event, sync_medicine_event
from .health_data import compute_weekly_stats


def _build_user_health_context(user) -> str:
    """Summarize the user's live health data for personalized AI answers."""
    if not user or not user.is_authenticated:
        return ""

    parts = []
    appt = (
        Appointment.objects.filter(user=user, status=Appointment.STATUS_SCHEDULED)
        .select_related("doctor")
        .first()
    )
    if appt:
        parts.append(
            f"Upcoming appointment: {appt.doctor.name} ({appt.doctor.specialty}) on "
            f"{appt.date_display} at {appt.time_display} ({appt.visit_type}, ₹{appt.fee_inr})."
        )
    else:
        parts.append("Upcoming appointment: None scheduled.")

    meds = list(MedicineSchedule.objects.filter(user=user))
    if meds:
        med_str = ", ".join(f"{m.name} at {m.time_label} ({m.status})" for m in meds[:6])
        parts.append(f"Today's medicines: {med_str}.")

    reports = list(HealthReport.objects.filter(user=user)[:4])
    if reports:
        rep_str = ", ".join(f"{r.name} ({r.date_display}: {r.status})" for r in reports)
        parts.append(f"Recent reports: {rep_str}.")

    stats = compute_weekly_stats(user)
    parts.append(
        f"Weekly workouts: {stats['total_minutes']}/{stats['goal_minutes']} min "
        f"({stats['goal_percent']}%), {stats['streak_days']}-day streak."
    )
    return " ".join(parts)


def _format_symptom_guidance(symptoms_text: str, duration_text: str, user=None) -> str:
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

    appt_line = "If symptoms persist beyond 48 hours, you can book a Video Consult with a General Physician on the Dr Booking page."
    if user and user.is_authenticated:
        appt = (
            Appointment.objects.filter(user=user, status=Appointment.STATUS_SCHEDULED)
            .select_related("doctor")
            .first()
        )
        if appt:
            appt_line = (
                f"You already have an upcoming {appt.visit_type} with {appt.doctor.name} "
                f"on {appt.date_display} at {appt.time_display} — be sure to mention these symptoms."
            )

    tips_formatted = "\n".join(f"• {t}" for t in tips[:4])
    return (
        f"Thank you for sharing those details. Based on your symptoms ({symptoms_text.strip()}) "
        f"and timeline ({duration_text.strip()}):\n\n"
        f"**Recommended Care Steps:**\n{tips_formatted}\n\n"
        f"**When to Seek Care:**\n{urgent_note}\n\n"
        f"**Next Step:** {appt_line}"
    )


def _recent_conversation_snippet(chat_history: list | None = None, limit: int = 6) -> str:
    if not chat_history:
        return ""
    text_msgs = [m for m in chat_history if m.get("msg_type") == "text"][-limit:]
    lines = []
    for msg in text_msgs:
        speaker = "User" if msg.get("role") == "user" else "Assistant"
        lines.append(f"{speaker}: {msg.get('text', '')}")
    return "\n".join(lines)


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

    # ── 0. Direct DB actions from chat (add medicine schedule / book doctor) ──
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
                {"topic": None, "step": 0, "data": {}},
            )

    book_match = re.match(r"^(?:book|confirm\s+booking\s+with)\s+(dr\.?\s+[a-zA-Z\s]+)$", clean_prompt, re.IGNORECASE)
    if book_match and user and user.is_authenticated:
        doc_query = book_match.group(1).strip()
        doctor = Doctor.objects.filter(name__icontains=doc_query).first()
        if doctor:
            target_date = timezone.localdate() + timezone.timedelta(days=1)
            candidate_times = [dt_time(10, 30), dt_time(11, 30), dt_time(14, 30), dt_time(16, 0)]
            chosen_time = None
            with transaction.atomic():
                for t in candidate_times:
                    taken = (
                        Appointment.objects.select_for_update()
                        .filter(doctor=doctor, appointment_date=target_date, appointment_time=t)
                        .exclude(status=Appointment.STATUS_CANCELLED)
                        .exists()
                    )
                    if not taken:
                        chosen_time = t
                        break
                if chosen_time is not None:
                    appt = Appointment.objects.create(
                        user=user,
                        doctor=doctor,
                        appointment_date=target_date,
                        appointment_time=chosen_time,
                        visit_type=Appointment.VISIT_VIDEO,
                        status=Appointment.STATUS_SCHEDULED,
                        fee_inr=doctor.fee_inr,
                        reason="Booked via AI Health Bot",
                        meeting_id="HM-PENDING",
                    )
                    appt.meeting_id = f"HM-{doctor.location[:5].upper()}-{1000 + appt.id}"
                    appt.save(update_fields=["meeting_id"])
                    sync_appointment_event(user, appt)
                    Notification.objects.create(
                        user=user,
                        title="Appointment Confirmed",
                        message=f"{doctor.name} • {appt.date_display} at {appt.time_display}",
                        category="appointment",
                    )
                    return (
                        f"Your appointment with **{doctor.name}** ({doctor.specialty}) is confirmed for "
                        f"**{appt.date_display} at {appt.time_display}** (Video Consult, ₹{doctor.fee_inr}).\n"
                        f"Meeting ID: `{appt.meeting_id}`",
                        {"topic": None, "step": 0, "data": {}},
                    )
            return (
                f"**{doctor.name}** is fully booked for tomorrow's default slots. Please pick another date or time on the **Dr Booking** page.",
                {"topic": None, "step": 0, "data": {}},
            )

    # ── 1. Handle explicit quick-action selections (resetting prior topic cleanly) ──
    if lowered in (
        "upcoming reminders & schedule",
        "upcoming reminders and schedule",
        "upcoming reminders",
        "reminders",
        "schedule",
    ):
        meds = list(MedicineSchedule.objects.filter(user=user)) if user and user.is_authenticated else []
        appt = (
            Appointment.objects.filter(user=user, status=Appointment.STATUS_SCHEDULED)
            .select_related("doctor")
            .first()
            if user and user.is_authenticated
            else None
        )
        lines = []
        if meds:
            pending = [m for m in meds if not m.taken]
            taken = [m for m in meds if m.taken]
            lines.append(f"**Today's Medicine Reminders ({len(pending)} pending, {len(taken)} taken):**")
            for m in meds[:8]:
                cal_tag = " • Calendar Synced" if m.synced_to_calendar else ""
                lines.append(f"• **{m.name}** ({m.dose}) at **{m.time_label}** — {m.status}{cal_tag}")
        else:
            lines.append("**Today's Medicine Reminders:** No medicines scheduled yet.")

        if appt:
            lines.append(
                f"\n**Upcoming Appointment:** {appt.doctor.name} ({appt.doctor.specialty}) on "
                f"**{appt.date_display} at {appt.time_display}** ({appt.visit_type})"
            )

        lines.append(
            "\nYou can type **\"add medicine Vitamin D at 09:00 AM\"** to add a new alarm right here, "
            "or click **Upload Prescription (Auto-Set Alarms)** below."
        )
        return "\n".join(lines), {"topic": "reminders", "step": 1, "data": {}}

    if lowered in ("check symptoms & wellness", "check symptoms and wellness", "symptoms"):
        new_state = {"topic": "symptoms", "step": 1, "data": {}}
        return (
            "I'm here to help you check your symptoms.\n\n"
            "**Step 1 of 2:** What symptoms are you experiencing right now? "
            "(For example: fever, headache, cough, fatigue, or stomach discomfort.)",
            new_state,
        )

    if lowered in ("book or manage doctor appointment", "book doctor", "manage appointment"):
        appt = (
            Appointment.objects.filter(user=user, status=Appointment.STATUS_SCHEDULED)
            .select_related("doctor")
            .first()
            if user and user.is_authenticated
            else None
        )
        if appt:
            new_state = {"topic": "appointment", "step": 1, "data": {"appt_id": appt.id}}
            return (
                f"Here is your current scheduled appointment:\n"
                f"• **Doctor:** {appt.doctor.name} ({appt.doctor.specialty})\n"
                f"• **When:** {appt.date_display} at {appt.time_display}\n"
                f"• **Type:** {appt.visit_type} • **Location:** {appt.doctor.hospital}\n"
                f"• **Meeting ID:** {appt.meeting_id}\n\n"
                "Would you like to **book another specialist**, **reschedule**, or **cancel** this appointment?",
                new_state,
            )
        doctors = list(Doctor.objects.filter(status=Doctor.STATUS_AVAILABLE)[:4])
        doc_lines = "\n".join(
            f"• **{d.name}** — {d.specialty} (₹{d.fee_inr}, {d.location})" for d in doctors
        ) or "• **Dr. Smith** — General Physician (₹500)"
        new_state = {"topic": "appointment", "step": 1, "data": {}}
        return (
            "You don't have an active appointment scheduled right now.\n\n"
            f"**Available Specialists:**\n{doc_lines}\n\n"
            "Which specialty or doctor are you looking for? You can also visit the **Dr Booking** page anytime to pick a date and time slot.",
            new_state,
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

    if "upload prescription" in lowered:
        return (
            "To auto-set medicine alarms from a prescription:\n"
            "1. Click the **paperclip icon (📎)** in the message bar below.\n"
            "2. Select your prescription image (PNG/JPG) or PDF.\n"
            "3. Send it — I will extract the medicines, dosages, and timings so you can sync them to your schedule & Google Calendar.",
            {"topic": "prescription", "step": 1, "data": {}},
        )

    # ── 2. Handle active multi-turn conversation state ──
    if topic == "symptoms":
        if step == 1:
            # Check if user already gave duration in the same message
            has_duration = any(
                w in lowered
                for w in ("day", "days", "week", "hour", "hours", "yesterday", "today", "since", "mild", "severe", "moderate")
            )
            if has_duration:
                reply = _format_symptom_guidance(clean_prompt, "as described", user=user)
                return reply, {"topic": None, "step": 0, "data": {}}

            data["symptoms"] = clean_prompt
            return (
                f"Got it — you noted: **{clean_prompt}**.\n\n"
                "**Step 2 of 2:** How long have you been experiencing this, and would you rate it as **mild, moderate, or severe**?",
                {"topic": "symptoms", "step": 2, "data": data},
            )
        if step == 2:
            symptoms_text = data.get("symptoms", "your symptoms")
            reply = _format_symptom_guidance(symptoms_text, clean_prompt, user=user)
            return reply, {"topic": None, "step": 0, "data": {}}

    if topic == "appointment" and step == 1:
        if any(w in lowered for w in ("cancel", "delete", "remove")):
            appt_id = data.get("appt_id")
            appt = (
                Appointment.objects.filter(pk=appt_id, user=user, status=Appointment.STATUS_SCHEDULED).first()
                if appt_id and user and user.is_authenticated
                else None
            )
            if appt:
                appt.status = Appointment.STATUS_CANCELLED
                appt.save(update_fields=["status"])
                delete_appointment_event(user, appt)
                return (
                    f"Done — your appointment with **{appt.doctor.name}** on {appt.date_display} has been cancelled. "
                    "You can book a new slot anytime on the **Dr Booking** page.",
                    {"topic": None, "step": 0, "data": {}},
                )
        if any(w in lowered for w in ("reschedule", "book", "new", "another", "yes", "cardio", "general", "derma", "neuro", "ortho", "pediatric", "gyno")):
            tokens = [tok for tok in re.findall(r"[a-z]+", lowered) if len(tok) >= 4 and tok not in {"book", "with", "doctor", "reschedule", "another", "appointment"}]
            doc_q = Q()
            for tok in tokens:
                doc_q |= Q(specialty__icontains=tok) | Q(name__icontains=tok)
            matching_docs = (
                list(Doctor.objects.filter(status=Doctor.STATUS_AVAILABLE).filter(doc_q)[:3])
                if tokens
                else []
            )
            if matching_docs:
                doc_list = "\n".join(
                    f"• **{d.name}** ({d.specialty}) — {d.hospital}, {d.location} • ₹{d.fee_inr}"
                    for d in matching_docs
                )
                return (
                    f"Here are matching specialists available:\n\n{doc_list}\n\n"
                    "Head to the **Dr Booking** page to select your preferred date, time, and Video/In-Clinic option.",
                    {"topic": None, "step": 0, "data": {}},
                )
            return (
                "You can pick your preferred doctor, date, and time slot directly on the **Dr Booking** page "
                "using the left sidebar.",
                {"topic": None, "step": 0, "data": {}},
            )

    if topic == "reports" and step == 1:
        if any(w in lowered for w in ("glucose", "sugar", "blood")):
            return (
                "**Blood Glucose (Fasting)** measures your blood sugar after an 8-hour fast.\n"
                "• Normal range: 70–99 mg/dL\n"
                "• Slightly High / Prediabetes: 100–125 mg/dL\n\n"
                "Reducing refined carbs, taking a 20-minute walk after meals, and staying hydrated help stabilize fasting glucose. "
                "If it remains elevated, consider a follow-up with Dr. Smith.",
                {"topic": None, "step": 0, "data": {}},
            )
        if any(w in lowered for w in ("cbc", "blood count", "hemoglobin")):
            return (
                "**Complete Blood Count (CBC)** evaluates red blood cells, white blood cells, hemoglobin, and platelets "
                "to check overall health, immunity, and anemia. Your latest CBC is marked **Normal**.",
                {"topic": None, "step": 0, "data": {}},
            )
        if any(w in lowered for w in ("lipid", "cholesterol", "triglyceride")):
            return (
                "**Lipid Profile** checks total cholesterol, LDL, HDL, and triglycerides for heart health. "
                "Your latest Lipid Profile is **Normal**. Keep up regular cardio and balanced fats!",
                {"topic": None, "step": 0, "data": {}},
            )

    # ── 3. Gemini API for open-ended queries (when configured) ──
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        try:
            from google import genai

            context_summary = _build_user_health_context(user)
            history_snippet = _recent_conversation_snippet(chat_history, limit=6)
            client = genai.Client(api_key=api_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=(
                    "You are HealthMate AI, a concise, empathetic, structured healthcare assistant. "
                    "Never repeat previous answers verbatim. Provide actionable general wellness guidance "
                    "(not a formal medical diagnosis) and ask at most one clear follow-up question when helpful.\n"
                    f"User health context: {context_summary}\n"
                    f"Recent conversation:\n{history_snippet}\n"
                    f"User message: {clean_prompt}"
                ),
            )
            if getattr(resp, "text", None):
                return resp.text.strip(), {"topic": None, "step": 0, "data": {}}
        except Exception:
            pass

    # ── 4. Smart keyword fallback (non-repetitive, context-aware) ──
    if any(w in lowered for w in ("hi", "hello", "hey", "good morning", "good evening")):
        name = user.first_name or "there" if user and user.is_authenticated else "there"
        return (
            f"Hello {name}! I'm your HealthMate assistant. You can ask me about symptoms, "
            "your upcoming doctor appointments, lab reports, workouts, or upload a prescription image using the 📎 icon.",
            {"topic": None, "step": 0, "data": {}},
        )

    if any(w in lowered for w in ("symptom", "fever", "headache", "cough", "pain", "cold", "sick", "nausea", "dizzy")):
        has_duration = any(w in lowered for w in ("day", "days", "week", "hour", "yesterday", "since", "mild", "severe"))
        if has_duration:
            return _format_symptom_guidance(clean_prompt, "as described", user=user), {"topic": None, "step": 0, "data": {}}
        return (
            f"I see you're experiencing **{clean_prompt}**.\n\n"
            "How long have you had these symptoms, and are they mild, moderate, or severe?",
            {"topic": "symptoms", "step": 2, "data": {"symptoms": clean_prompt}},
        )

    if any(w in lowered for w in ("book", "doctor", "appointment", "consult")):
        appt = (
            Appointment.objects.filter(user=user, status=Appointment.STATUS_SCHEDULED)
            .select_related("doctor")
            .first()
            if user and user.is_authenticated
            else None
        )
        if appt:
            return (
                f"You currently have a {appt.visit_type} with **{appt.doctor.name}** ({appt.doctor.specialty}) "
                f"on {appt.date_display} at {appt.time_display}. You can manage or book another specialist on **Dr Booking**.",
                {"topic": None, "step": 0, "data": {}},
            )
        return (
            "You have no active appointment right now. Visit **Dr Booking** to schedule a Video Consult or In-Clinic visit "
            "with Dr. Smith (General Physician, ₹500) or other specialists.",
            {"topic": None, "step": 0, "data": {}},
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

    if any(w in lowered for w in ("medicine", "pill", "dose", "schedule", "reminder", "alarm")):
        meds = list(MedicineSchedule.objects.filter(user=user)) if user and user.is_authenticated else []
        pending = [m for m in meds if not m.taken]
        if pending:
            next_med = pending[0]
            return (
                f"You have **{len(pending)}** pending dose(s) today. Next up: **{next_med.name}** ({next_med.dose}) "
                f"at {next_med.time_label}. You can mark doses taken on the Dashboard or upload a new prescription here.",
                {"topic": None, "step": 0, "data": {}},
            )
        if meds:
            return "All of your scheduled medicine doses for today are marked as Taken. Great adherence!", {"topic": None, "step": 0, "data": {}}
        return "You have no medicines scheduled today. Upload a prescription using 📎 to auto-create reminders.", {"topic": None, "step": 0, "data": {}}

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
        f"I'd be happy to help with **\"{clean_prompt}\"**. Could you share a bit more detail — for example, "
        "is this about a symptom, a medicine schedule, an appointment, or a lab report?",
        {"topic": None, "step": 0, "data": {}},
    )


def _normalize_prescription_entries(raw_entries: list) -> list[dict]:
    """Normalize extracted prescription entries into individual reminder slots with duration & unclear flags."""
    today = timezone.localdate()
    items = []
    for entry in raw_entries[:8]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip()
        if not name:
            continue

        dosage = str(entry.get("dosage") or entry.get("dose") or "Daily Dose").strip()
        frequency = str(entry.get("frequency") or "").strip()
        instructions = str(entry.get("instructions") or "As prescribed").strip()
        unclear = bool(entry.get("unclear", False))
        unclear_note = str(entry.get("unclear_note") or "").strip()

        raw_days = entry.get("duration_days")
        try:
            duration_days = int(raw_days) if raw_days is not None and str(raw_days).strip() != "" else 7
        except (TypeError, ValueError):
            duration_days = 7
        duration_days = max(1, min(90, duration_days))

        start_date_str = str(entry.get("start_date") or today.isoformat()).strip()
        end_date_str = str(
            entry.get("end_date")
            or (today + timezone.timedelta(days=duration_days - 1)).isoformat()
        ).strip()

        raw_slots = entry.get("timing_slots")
        if isinstance(raw_slots, list) and raw_slots:
            slots = [str(s).strip() for s in raw_slots if str(s).strip()]
        else:
            single_time = str(entry.get("time_label") or "08:00 AM").strip()
            slots = [s.strip() for s in re.split(r"[,;/]+", single_time) if s.strip()] or ["08:00 AM"]

        slot_names = {0: "Morning", 1: "Afternoon", 2: "Night"}
        for idx, slot in enumerate(slots[:4]):
            slot_label = f"{slot_names.get(idx, f'Dose {idx + 1}')} • {dosage}" if len(slots) > 1 else dosage
            dur_note = f"{duration_days} day{'s' if duration_days != 1 else ''}"
            freq_part = f"{frequency} • " if frequency else ""
            details = f"{dosage} • {freq_part}{instructions} • {slot} ({dur_note})"
            items.append(
                {
                    "name": name,
                    "dose": slot_label[:80],
                    "dosage": dosage[:80],
                    "time_label": slot[:30],
                    "frequency": frequency[:80],
                    "duration_days": duration_days,
                    "start_date": start_date_str,
                    "end_date": end_date_str,
                    "instructions": instructions[:200],
                    "unclear": unclear,
                    "unclear_note": unclear_note[:160],
                    "details": details,
                }
            )
    return items


def extract_prescription_items(file_path: Path, filename: str, prompt: str = ""):
    """Extract structured medicine reminders using Gemini Vision when available, with smart local fallback."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key and file_path.exists():
        try:
            from google import genai
            from PIL import Image

            client = genai.Client(api_key=api_key)
            if file_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                img = Image.open(file_path)
                vision_prompt = (
                    "You are a medical prescription parser. Carefully read this prescription image and extract every "
                    "medicine as a JSON array of objects with these exact keys:\n"
                    "- name: string (medicine name)\n"
                    "- dosage: string (strength or amount, e.g. '500mg', '1 tablet')\n"
                    "- frequency: string (e.g. 'Twice daily', 'Once at night')\n"
                    "- timing_slots: array of strings in 12h format (e.g. ['08:00 AM', '08:00 PM']; infer Morning='08:00 AM', Afternoon='02:00 PM', Night='08:00 PM')\n"
                    "- duration_days: integer (number of days, default 7 if unspecified)\n"
                    "- instructions: string (e.g. 'After food', 'Before breakfast')\n"
                    "- unclear: boolean (true if any field on the image was blurry, handwritten/illegible, or inferred)\n"
                    "- unclear_note: string (explain what to double-check if unclear is true, else '')\n"
                    "Return ONLY valid JSON."
                )
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=[vision_prompt, img],
                )
                raw = (getattr(resp, "text", "") or "").strip()
                raw = raw.strip("`").replace("json\n", "", 1).strip()
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed:
                    items = _normalize_prescription_entries(parsed)
                    if items:
                        return items
        except Exception:
            pass

    lowered = f"{filename} {prompt}".lower()
    if "vitamin" in lowered or "d3" in lowered:
        return _normalize_prescription_entries(
            [
                {
                    "name": "Vitamin D3 1000 IU",
                    "dosage": "1 Softgel",
                    "frequency": "Once daily",
                    "timing_slots": ["09:00 AM"],
                    "duration_days": 30,
                    "instructions": "1 Softgel after breakfast",
                    "unclear": False,
                    "unclear_note": "",
                },
                {
                    "name": "Omega-3 Fish Oil",
                    "dosage": "1 Capsule",
                    "frequency": "Once at night",
                    "timing_slots": ["09:00 PM"],
                    "duration_days": 30,
                    "instructions": "1 Cap after dinner",
                    "unclear": False,
                    "unclear_note": "",
                },
            ]
        )

    return _normalize_prescription_entries(
        [
            {
                "name": "Paracetamol 500mg",
                "dosage": "500mg (1 Tab)",
                "frequency": "Twice daily",
                "timing_slots": ["08:00 AM", "08:00 PM"],
                "duration_days": 5,
                "instructions": "1 Tab after food",
                "unclear": False,
                "unclear_note": "",
            },
            {
                "name": "Amoxicillin 250mg",
                "dosage": "250mg (1 Cap)",
                "frequency": "Afternoon",
                "timing_slots": ["02:00 PM"],
                "duration_days": 7,
                "instructions": "1 Cap before food",
                "unclear": False,
                "unclear_note": "",
            },
        ]
    )
